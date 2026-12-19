-- alert_rules.size_label 허용값 + 'any' 룰의 전세가율 금지.
-- matcher는 평형을 정확히 비교하므로 '84㎡'·'85' 같은 오타 룰은 급매·요약·전세가율이 영구 0건인데
-- v_alert_rules_check는 apt_seq·display_name만 봐서 ✅로 보인다. 값은 lib/matcher.compute_size_label + 'any'.
-- 'any'는 단지 전 평형을 한 중위값으로 묶어 전세가율이 무의미해 evaluate_jeonse_ratio가 건너뛴다 —
-- 값이 남아 있으면 켜져 있는 것처럼 보이므로 비우고 막는다.
UPDATE alert_rules SET min_jeonse_ratio = NULL WHERE size_label = 'any' AND min_jeonse_ratio IS NOT NULL;

ALTER TABLE alert_rules
  ADD CONSTRAINT alert_rules_size_label_check
  CHECK (size_label IN ('59', 'mid', '84', 'other', 'any'));

ALTER TABLE alert_rules
  ADD CONSTRAINT alert_rules_any_no_jeonse_ratio
  CHECK (size_label <> 'any' OR min_jeonse_ratio IS NULL);
