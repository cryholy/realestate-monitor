# 새벽 정시 수집 + 09:00 발송 분리

2026-12-29 · 상태: 승인 (2026-12-29) · 구현 계획: `docs/2026-12-29-dawn-collect-scheduled-send-plan.md`

## 왜

- 국토부 실거래 API는 영업일 신고분을 다음날 새벽 4시대(KST)에 공개한다. 03:45 전에 돈 실행은 한 배치 늦게 받고, 04:55 이후에 돈 실행은 전날분까지 받았다.
- 지금 monitor는 18:00 KST가 목표다. 공개 후 13시간쯤 늦게 받는다. GitHub schedule 지연(2026-08~09 관측: 중앙값 4시간 37분, 범위 3~8시간, 2026-12 중순에는 최대 17시간)을 거꾸로 계산해 13:23 KST에 예약해 두는 방식이라, 실제 실행 시각은 날마다 흔들린다.
- 사용자 요청: 수집은 새벽에 하고, 알림 발송 시각은 따로 정하고 싶다.
- 사용자 의도에 대한 설계자 이해: 가장 신선한 데이터를 매일 같은 시각에 한 번에 받아 보고, 밤·새벽에는 푸시를 받지 않으려는 것. 사용자가 밤 감시 경보를 무음으로 고른 것과 맞는다.

## 사용자 결정 (2026-12-29)

- 방식: 정시 수집 + 정한 시각 발송(대기열). "수집 직후 무음 발송"과 "GitHub 예약 시각만 변경"은 탈락.
- 수집: 화~토 05:30 KST. 수집 요일은 지금과 같다(일·월은 받을 신고분이 없다).
- 발송: 09:00 KST. monitor가 보내는 메시지 전부(일일 요약, 급매, 전세가율, 매매가 임계값)가 대상이다.
- 채널: 텔레그램 유지.

## 목표 / 비목표 / 안티목표

- 목표
  1. 화~토 05:30 KST 전후 수 분 안에 수집이 시작된다.
  2. monitor가 만든 텔레그램 메시지는 09:00 KST에 만든 순서대로 나간다.
  3. 수집이나 발송 어느 한쪽이 빠지면 그날 안에 알 수 있다.
- 비목표: 알림 판정·문구 내용 변경(일정 관련 문구만 고친다), rem-trend, recollect·backfill 일정, 채널 변경.
- 안티목표
  - 같은 메시지를 두 번 보낸다.
  - 대기열에 남은 메시지가 아무도 모르게 사라지거나 쌓인다.
  - 새벽에 푸시가 울린다.
  - 수동 점검 실행(`/rem-run`) 결과를 다음날 09:00까지 못 본다.

## 지금 구조 (바뀌는 곳)

- `.github/workflows/monitor.yml`: `schedule: "23 4 * * 2-6"`, `workflow_dispatch`(입력 `dry_run`), concurrency `rem-db`(queue max).
- `collector.main`: 수집 → 신규 판별 → 저장 → 매매가·급매·전세가율 알림을 `_deliver`로 각각 즉시 `send_telegram`. 발송에 성공하면 `alerts_sent`에 기록한다. 이어서 요약을 즉시 발송한다. 요약 발송에 실패하면 종료 코드 1이다(요약이 유일한 하트비트). 마지막으로 MV를 갱신한다.
- `.github/workflows/healthcheck.yml`: GitHub schedule 매일 09:30 UTC. `scripts/healthcheck.py`는 monitor.yml의 `event=schedule` 최신 run의 나이와 결론을 보고, 문제가 있으면 텔레그램으로 즉시 경보한다.
  - `MONITOR_OFF_WEEKDAYS`는 UTC 기준 {일, 월}이다.
  - `tests/test_healthcheck.py::test_rest_days_match_the_monitor_cron`이 monitor.yml cron을 파싱해 일치를 검사한다.
- `/rem-run`(`~/personal-labs/.claude/commands/rem-run.md`): `gh workflow run monitor.yml`(dry 옵션).
- 일정 문구: README, monitor.yml 주석, healthcheck 경보 문구·docstring에 "화~토 18:00경"이 있다.

## 검토한 방법

| | 내용 | 판단 |
|---|---|---|
| A | GitHub 예약 시각만 새벽으로 옮김 | 탈락. 지연 3~8시간(최대 17시간)이라 실행이 아침~낮으로 흔들리고, 발송 시각을 분리할 수 없다 |
| B | pg_cron 정시 트리거 + 수집 직후 무음 발송 | 탈락(사용자). 발송 시각을 정할 수 없다 |
| C | pg_cron 정시 트리거 + DB 대기열 + 09:00 별도 발송 | **선택 (2026-12-29)** |

텔레그램 봇 API에서 예약 발송 기능을 찾지 못했다(`disable_notification` 무음 발송만 확인). 그래서 발송 시각 분리는 직접 구현한다.

## 설계

### 1. 정시 트리거: Supabase pg_cron → GitHub workflow_dispatch

- 확장 `pg_cron`, `pg_net`을 켠다. 이 프로젝트에서 사용 가능함을 확인했고, 아직 설치 전이다. Vault는 이미 설치돼 있다.
- **토큰은 사용자가 직접 만든다.** GitHub fine-grained PAT, 대상 repo `cryholy/realestate-monitor`만, 권한 Actions 읽기·쓰기. 사용자가 Supabase SQL editor에서 Vault에 `github_dispatch_token` 이름으로 넣는다. 토큰 값은 Claude 대화·코드·repo 어디에도 들어가지 않는다.
- DB 함수 `dispatch_workflow(p_workflow text)`:
  - Vault에서 토큰을 읽는다.
  - `pg_net`으로 `POST https://api.github.com/repos/cryholy/realestate-monitor/actions/workflows/{p_workflow}/dispatches`를 보낸다. 본문은 `{"ref":"main","inputs":{"trigger":"cron"}}`이다.
  - `SECURITY DEFINER`, `search_path` 고정. PUBLIC·anon·authenticated의 EXECUTE를 모두 회수한다.
  - 호출 가능한 워크플로는 `monitor.yml`·`send.yml` 허용 목록으로 제한한다.
  - GitHub API가 요구하는 `User-Agent`·`Accept`·`X-GitHub-Api-Version` 헤더를 붙인다(설계자 판단).
- pg_cron 잡:
  - `rem-monitor`: 화~토 05:30 KST → `dispatch_workflow('monitor.yml')`.
  - `rem-send`: 매일 09:00 KST → `dispatch_workflow('send.yml')`.
  - Supabase pg_cron은 UTC 기준으로 알고 있다(빌더가 `cron.timezone`으로 확인). UTC면 각각 `30 20 * * 1-5`, `0 0 * * *`이다.
- `pg_net`은 비동기다. 토큰 만료(401) 같은 디스패치 실패는 DB 응답 테이블에만 남는다. 이 경우는 4의 GitHub schedule 감시가 "실행 없음"으로 잡는다.
- `monitor.yml`에서 `schedule`을 지운다(이중 실행 방지).
- `monitor.yml`·`send.yml`에 `workflow_dispatch` 입력 `trigger`(cron | manual, 기본 manual)를 두고 `run-name`에 드러낸다. 자동 실행과 수동 실행이 둘 다 workflow_dispatch라서, 감시가 자동 실행만 골라 볼 근거가 필요하다.

### 2. 대기열: `outbox` 테이블 (migration 011)

- 한 행 = 텔레그램 메시지 한 통.
  - 종류: summary, price, geupmae, jeonse. CHECK로 제한한다.
  - 본문
  - 만든 시각
  - 보낸 시각(미발송이면 NULL)
  - 마지막 오류
- RLS를 켜고 service_role 정책을 둔다(006과 같은 패턴).
- collector는 `send_telegram` 대신 `outbox`에 INSERT한다.
  - `alerts_sent` 기록은 INSERT 성공 직후, 지금 "발송 성공 직후"와 같은 자리에서 한다. 그래서 중복 방지 키는 그대로 동작한다.
  - INSERT 실패는 지금의 발송 실패와 똑같이 다룬다. 해당 단계가 실패하면 요약 머리에 `⚠️ 알림 단계 실패`를 붙인다.
  - 요약 INSERT에 실패하면 종료 코드 1이다(하트비트 유지).
- dry-run은 지금처럼 로그만 남기고 INSERT하지 않는다.

### 3. 발송: `send.yml` + `scripts/send_outbox.py`

- `send.yml`은 `workflow_dispatch` 전용이고 concurrency는 `rem-db`(queue max)다. 수집이 늦게 끝나면 기다렸다가 보내므로, 대기열의 절반만 보내는 일이 없다.
- 미발송 행을 만든 순서(만든 시각, id)대로 보내고 보낸 시각을 기록한다.
- 한 통이 실패하면 거기서 멈추고 종료 코드 1이다. 순서를 지키고, 다음 발송 때 이어서 보낸다.
- 텔레그램 발송은 성공했는데 보낸 시각 기록이 실패하면, 그 한 통이 다음 발송 때 한 번 더 나갈 수 있다. 이 경우 로그를 남기고 종료 코드 1로 끝낸다. DB 쓰기와 텔레그램이 연달아 실패하는 드문 경우라 중복 한 통은 감수한다. 메시지가 사라지는 쪽보다 낫다(설계자 판단).
- 발송은 매일 09:00이다. 일·월은 대개 대기열이 비어 아무것도 나가지 않는다. 토요일에 못 보낸 메시지는 화요일이 아니라 일요일 09:00에 나간다(설계자 판단).
  - 질문할 때는 "발송도 화~토만"이라고 안내했으므로 승인 때 짚는다.
- 수집이 09:00까지 끝나지 않으면, 같은 concurrency 그룹이라 send가 기다렸다가 그날 바로 보낸다.
  - 질문할 때 안내한 "다음 발송 때 함께"보다 빠르다.
- 대기열이 비어 있을 때:
  - 오늘이 화~토(KST)이고 오늘 05:00 KST 이후 만든 요약이 없으면 `⚠️ 오늘 05:30 수집 결과가 없습니다 — Actions 확인` 한 통을 보낸다. 이 경고는 대기열을 거치지 않고 직접 보낸다.
  - 일·월은 조용히 끝낸다.
- 09:00 발송은 소리 있게 보낸다(무음 아님).

### 4. 감시: healthcheck

- 계속 GitHub schedule로 돈다. pg_cron·토큰과 고장 경로가 달라서 백스톱 역할을 한다.
- 대상은 monitor.yml과 send.yml의 `trigger=cron` run이다. 최신 run의 나이와 결론을 판정하는 방식은 지금과 같다.
- 쉬는 요일: monitor의 자동 run은 이제 UTC 월~금 20:30에 시작한다. 그래서 `MONITOR_OFF_WEEKDAYS`(UTC) = {토, 일}이 된다. send는 매일 돌아서 쉬는 날이 없다.
  - 일치 테스트의 기준이 monitor.yml cron에서 pg_cron 잡 정의(migration SQL)로 옮겨 간다. 테스트도 그쪽을 읽게 바꾼다.
- 경보 문구와 docstring의 "화~토 18:00경"을 새 일정으로 고친다.
- **밤 경보는 무음(사용자 결정, 2026-12-29):** 22:00~08:00 KST에 보내는 감시 경보는 텔레그램 `disable_notification`을 켜서 소리·진동 없이 보낸다.
  - 실행 시각(GitHub schedule 09:30 UTC)과 요일 경계 판정은 그대로 둔다.
  - `lib/notifier.send_telegram`에 무음 옵션을 더한다. 기본값은 지금처럼 소리 있음이다.

### 5. 수동 실행: `/rem-run`

- 실제 실행은 monitor.yml(`trigger=manual`)을 디스패치하고, 이어서 send.yml(`trigger=manual`)을 바로 디스패치한다. 같은 concurrency 그룹이라 수집이 끝나면 곧바로 발송된다.
  - 설계자 판단: 수동 점검은 결과를 바로 보고 싶을 때 쓴다고 본다.
- dry-run은 지금과 같다.

### 6. 문서·주석

- README 일정 설명
- monitor.yml 주석: 지연 역산 설명을 지우고 pg_cron 트리거 설명으로 바꾼다.
- healthcheck 문구·docstring
- `rem-run.md`
- 요약 머리 문구: "다음 예정 실행은 길면 사흘 뒤" 같은 일정 관련 문구

## 배포 순서

1. migration: `outbox`, `dispatch_workflow`, 확장. 잡은 아직 등록하지 않는다.
2. `send.yml`과 `send_outbox.py`만 먼저 배포한다. collector는 아직 즉시 발송 그대로다.
   - 대기열이 비어 있으므로 메시지가 쌓이지 않는다.
   - healthcheck도 아직 바꾸지 않아 오탐이 나지 않는다.
3. 사용자가 PAT를 만들어 Vault에 등록한다.
4. `select dispatch_workflow('send.yml')`을 한 번 수동 호출한다. run이 뜨고, 대기열이 비어 있으면 아무 일 없이 끝나는지 확인한다.
5. 전환은 하루에 한꺼번에 한다(설계자 판단: 중간 상태의 메시지 적체와 감시 오탐 방지).
   - collector 대기열 전환
   - healthcheck 전환
   - `monitor.yml` schedule 삭제
   - pg_cron 잡 2개 등록
   - 문서 갱신

## 위험

- PAT가 만료되면 디스패치가 401로 실패해 수집과 발송이 모두 멈춘다. 감시가 "실행 없음"으로 잡지만 최대 하루 반 늦을 수 있다. 만료일을 기록해 둔다.
- workflow_dispatch도 GitHub 상황에 따라 늦게 시작될 수 있다. 보통은 수 분 안이다.
- 수집이 09:00을 넘기면, 같은 concurrency 그룹이라 send가 기다렸다가 보낸다. data.go.kr 장애 때 서킷 브레이커는 약 5분, job 타임아웃은 20분이다.
- 일요일에는 recollect(약 35분, 같은 그룹)가 09:00 send를 잠깐 밀 수 있다. 일요일 대기열은 보통 비어 있다.

## 빌더에게 맡기는 것

- `outbox` 컬럼 세부, 보존 기간(보낸 행을 지울지, 며칠 뒤 지울지)
- `send_outbox.py` 구조, 재시도 횟수
- `trigger` 입력·`run-name` 표기, healthcheck 필터 구현
- healthcheck 허용 나이 조정 여부(정시라 줄일 수 있지만 오탐 0이 우선)
- 테스트 구성: pytest, 기존 `tests/` 구조, TDD
