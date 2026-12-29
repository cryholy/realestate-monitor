# realestate_monitor

서울 9개 구(성동·광진·마포·서초·강남·송파·용산·동작·강동)와 성남 분당구 아파트 매매·전월세 거래를 화~토요일마다 Supabase에 누적하고, 관심단지 거래를 텔레그램으로 알린다 — 자기 시세 대비 −8% 이하 정상매물은 급매 조사 신호로 따로 보내고, 관심단지 새 거래는 실행마다 요약 끝에 한 줄씩 붙인다(설계: `docs/2026-12-19-watchlist-alert-design.md`). 룰별 가격선(`max_price_만원`)·전세가율 임계값 알림도 남아 있다. 사이클·갭 분석은 Supabase Studio Reports에서 시각화.

## 인프라

- **GitHub Actions** (private repo) — Supabase pg_cron이 정시에 디스패치한다(`sql/012_cron_jobs.sql`). 화~토 05:30 KST에 `monitor.yml`이 수집해 알림을 `outbox` 대기열에 쌓고, 매일 09:00 KST에 `send.yml`이 텔레그램으로 보낸다. 국토부가 영업일 신고분을 다음날 04시대에 공개해 일·월 새벽에는 받을 게 없다. 주말 신고분은 화요일 실행이 함께 받는다. GitHub schedule은 3~17시간 밀려 자동 실행에 쓰지 않고, 감시(`healthcheck.yml`)만 일부러 schedule로 돈다(pg_cron과 고장 경로 분리).
- **디스패치 토큰** — GitHub fine-grained PAT(이 repo만, Actions 읽기·쓰기)를 Supabase Vault `github_dispatch_token`에 둔다. 만료되면 수집·발송이 함께 멈추고 healthcheck가 최대 하루 반 뒤 알린다. 갱신은 새 토큰을 Vault의 같은 이름 secret에 덮어쓴다. 지금 토큰은 만료 없이 등록했다(2026-12-30).
- **GitHub API 버전** — `dispatch_workflow`가 고정한 `X-GitHub-Api-Version: 2022-11-28`은 2028-03-10 종료(응답 `sunset` 헤더). 그 전에 `sql/011`의 버전을 올려 다시 적용한다 — 새 버전은 성공 응답이 204가 아니라 200이다.
- **Supabase** (PostgreSQL, 무료 500MB)
- **Metabase Cloud** (대시보드, 무료)
- **Telegram Bot** (알림)

비용: 0원.

## 셋업

### 1. 외부 계정 (사용자)

| 서비스 | 작업 | 메모 |
|---|---|---|
| 공공데이터포털 | 국토부 매매·전월세 API 활용신청 | service key 발급 |
| Telegram | BotFather에서 봇 생성 → token + chat_id | |
| GitHub | private repo `realestate-monitor` 생성 + 2FA | 로컬 `gh`용 PAT(`repo`, `workflow` scope). pg_cron 디스패치용 토큰은 따로 fine-grained로(3단계) |
| Supabase | 새 프로젝트 + DB 비밀번호 + Service Role Key | |

### 2. 로컬 .env 작성

```bash
cp .env.example .env
# 편집: 5개 키 모두 입력
```

### 3. SQL 마이그레이션 적용 (Supabase Studio)

Studio → SQL Editor에서 **반드시 아래 순서대로** 실행 (006은 004에, 005/007은 앞 단계에 의존):
- `sql/001_initial_schema.sql` — 4개 테이블
- `sql/002_views.sql` — view·MV·median RPC 초기본
- `sql/004_districts_and_sgg_name.sql` — districts 테이블 + MV에 sgg_name
- `sql/005_security_phase_a.sql` — search_path 하드닝 + MV API 노출 차단(REVOKE)
- `sql/006_security_phase_b_rls.sql` — 전 테이블 RLS 활성화 + service_role 정책
- `sql/007_cancel_filter_and_any_size.sql` — 매매 median RPC/MV를 취소거래 제외 + `size_label='any'` 지원으로 대체 (005의 search_path·REVOKE, 004의 sgg_name을 재명시해 유지)
- `sql/008_watch_reference.sql` — 관심단지 급매 알림·일일 요약용 기준 통계 RPC `watch_reference` (없으면 모든 관심단지 거래가 `기준 조회 실패`로 나오고 급매 알림이 울리지 않음)
- `sql/009_district_bundang.sql` — `districts`에 분당구(41135) 추가 (`collector.py`의 `DISTRICT_LAWD_CDS`와 짝)
- `sql/010_alert_rules_size_label_check.sql` — `alert_rules.size_label`을 `59`·`mid`·`84`·`other`·`any`로 제한하고, `any` 룰의 `min_jeonse_ratio`를 비운 뒤 금지 (켜진 것처럼 보이지만 평가되지 않는 룰 방지)
- `sql/011_outbox_and_dispatch.sql` — pg_cron·pg_net 확장, 알림 대기열 `outbox`, 디스패치 함수 `dispatch_workflow` (없으면 collector의 요약 저장이 매번 실패해 run이 1로 끝난다)
- Vault 등록 — Supabase 대시보드 Vault 화면에서 `github_dispatch_token`(fine-grained PAT: 이 repo만, Actions 읽기·쓰기). SQL Editor에 붙여 넣으면 쿼리 기록에 남는다

또는 Supabase MCP 자동 적용.

### 4. 로컬 의존성

```bash
python3.11 -m pip install --user -r requirements.txt
```

> Python 3.11+ 필수.

### 5. 백필 (1회성)

```bash
python3.11 scripts/backfill.py --months 12
# 10개 구 × 12개월 × 매매·전세 = 240회 이상 API 호출 (1,000건 넘는 구·월은 페이지 수만큼 더)
```

로컬 Python이 TLS 프록시에 막히는 환경에서는 Actions의 `backfill.yml`을 수동 실행한다. 구를 새로 넣을 때는 `lawd`에 그 구 코드만 넣어 기존 구를 다시 받지 않는다 (예: `gh workflow run backfill.yml -f months=19 -f lawd=41135`).

- 백필은 구·월 단위로 바로 저장하고, 실패한 구·월이 있으면 목록을 남기고 1로 끝난다. 월만 고르는 옵션은 없어 그 구를 `lawd`로 다시 돌린다. 서킷 브레이커로 조기 종료했으면 목록 밖의 구·월도 비어 있으니 같은 인자로 전체를 다시 돌린다.
- 백필은 신규 판정·알림을 하지 않는다. 최근 2개월을 포함해 돌리면 마지막 cron 뒤 공개된 거래를 백필이 먼저 넣어, 그 거래의 급매·요약 줄이 나가지 않는다. 그래서 새 구는 백필을 먼저 끝낸 뒤 관심단지로 등록한다.
- `recollect.yml`이 매주(일요일 새벽 예정) 3~8개월 전을 `--skip-recent 2`로 다시 저장한다. 일일 수집 창(최근 2개월)보다 늦게 들어온 신고·정정·해제와 그날 실패한 배치를 메우는 용도이며 알림은 없다.

### 6. 관심 매물 등록 (Supabase Studio)

```sql
-- 단지 검색
SELECT * FROM v_complexes
WHERE apt_name LIKE '%예시단지A%' AND sgg_cd = '11710';

-- alert_rules INSERT — max_price_만원은 선택(NULL이면 가격선 알림 없이 급매·요약만).
-- size_label 'any'는 평형이 섞여 전세가율을 계산하지 않으므로 min_jeonse_ratio를 비운다(010 CHECK).
-- 같은 단지 평형별 룰은 display_name을 같게 둔다(rem-trend가 apt_seq·display_name으로 묶어, 다르면 같은 단지가 두 줄로 나옴).
INSERT INTO alert_rules (apt_seq, display_name, size_label, max_price_만원, min_jeonse_ratio)
VALUES ('11000-0001', '예시단지A', '84', NULL, 0.65);

-- 검증
SELECT * FROM v_alert_rules_check;
```

### 7. 백필된 거래에 dedup 키 미리 채우기

```bash
python3.11 scripts/seed_alerts_sent.py
```

### 8. GitHub Secrets 등록

```bash
gh secret set MOLIT_SERVICE_KEY
gh secret set TELEGRAM_BOT_TOKEN
gh secret set TELEGRAM_CHAT_ID
gh secret set SUPABASE_URL
gh secret set SUPABASE_SERVICE_ROLE_KEY
```

또는 GitHub repo → Settings → Secrets에서 수동 등록.

### 9. 수동 첫 실행

```bash
gh workflow run monitor.yml -f dry_run=true
gh run watch
```

로그·DB 검증 후 `dry_run=false`로 정식 가동. 자동 실행은 마지막에 `sql/012_cron_jobs.sql`(pg_cron 잡 `rem-monitor` 화~토 05:30 KST·`rem-send` 매일 09:00 KST)을 적용해 켠다 — 시드(7)·시크릿(8)·검증 전에 켜면 첫 실행이 실패하거나 알림이 몰려 나간다. 실제 실행은 수집 뒤 `gh workflow run send.yml`로 대기열을 바로 보낸다(안 하면 다음 09:00에 나간다).

### 10. Metabase 가동

1. metabase.com/cloud 가입
2. New Database → PostgreSQL → Supabase 연결
3. 대시보드 생성 (쿼리는 `docs/2026-05-04-system-design.md` 5절 참조)

## 운영

```bash
# 수동 실행
python3.11 collector.py --dry-run

# 단지 추가
# Supabase Studio → alert_rules 테이블에 row INSERT

# 수동 수집 → 발송(수집은 대기열에 쌓기만 한다). send는 monitor run이 목록에 생긴 뒤에 — 먼저 생기면 빈 대기열만 보낸다
gh workflow run monitor.yml
gh workflow run send.yml
```

## 테스트

```bash
python3.11 -m pytest tests/ -v
```

## 디렉토리

- `collector.py` — 메인 엔트리
- `lib/` — 모듈 (api, matcher, db, triggers, notifier)
- `sql/` — 스키마·view·MV·RPC
- `scripts/` — 백필·seed
- `.github/workflows/` — monitor(수집)·send(발송)·healthcheck(감시)·recollect(주간 재수집)·backfill
- `tests/` — 단위 테스트
- `docs/` — 설계·plan 문서
