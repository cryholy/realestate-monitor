-- 대기열로 바꾼 코드(collector·send.yml)가 main에 올라간 뒤 적용한다 — 그 전에 걸면 옛 코드가 새벽에 돈다.
-- 시각은 UTC(cron.timezone = GMT). 이 파일이 일정의 단일 원천이고 테스트가 읽는다(tests/_cron.py).

-- 화~토 05:30 KST 수집: 국토부가 전날 신고분을 04시대에 공개하고, 일·월 새벽엔 받을 게 없다.
select cron.schedule('rem-monitor', '30 20 * * 1-5', $$select public.dispatch_workflow('monitor.yml')$$);

-- 매일 09:00 KST 발송(사용자 결정 2026-12-29): 일·월은 대개 대기열이 비어 아무것도 나가지 않는다.
select cron.schedule('rem-send', '0 0 * * *', $$select public.dispatch_workflow('send.yml')$$);
