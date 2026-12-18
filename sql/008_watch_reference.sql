-- 008: 관심단지 거래 1건의 기준 통계 RPC (급매 알림·일일 요약 새 거래용)
--
-- 설계: docs/2026-12-19-watchlist-alert-design.md
-- median_sale_price(007)를 재사용하지 않는 이유:
--   - 저층(≤2층)·직거래를 포함해 급매 기준가가 오염된다(rem-trend가 걸러내는 것과 같은 문제).
--   - size_label='other'·'mid'는 여러 면적을 묶어 125㎡와 158㎡가 섞인다 → 라벨 안에서 반올림 면적으로 다시 나눈다.
--     59·84는 라벨만 쓴다: 한 평형 안에 59.39㎡·59.9㎡ 같은 타입이 있어 반올림하면 59와 60으로 갈린다.
--     p_area는 API 원본 자릿수로 오므로 저장 컬럼(numeric(6,2))과 같게 맞춘 뒤 반올림한다 — 76.497이 76, 저장된 76.50이 77로 갈리는 것 방지.
--   - 전세가율 알림이 그대로 쓰고 있어 의미를 바꿀 수 없다.
-- 기준가 선택(180일 표본 ≥3 → 365일 ≥3)은 테스트 가능하도록 Python(lib/triggers.py)에서 한다.
-- 직전 거래일은 정상 여부와 무관하게 취소만 뺀다("N일 만의 거래" 태그는 거래 발생 자체가 의미).
--
-- ✅ 적용됨: 2026-12-19 프로덕션(flsbxpjywjuhylfwnrby)에 마이그레이션 'watch_reference_by_size_label'로 적용
--    (같은 날 먼저 적용한 3인자판 'watch_reference'를 DROP 후 대체).
--    이어서 'watch_reference_area_scale'로 p_area 자릿수 맞춤 반영.

DROP FUNCTION IF EXISTS watch_reference(text, numeric, date);

CREATE OR REPLACE FUNCTION watch_reference(
  p_apt_seq text,
  p_size_label text,
  p_area numeric,
  p_before date
) RETURNS TABLE(med_180 integer, n_180 integer, med_365 integer, n_365 integer, last_deal_date date)
LANGUAGE sql STABLE
SET search_path = pg_catalog, public
AS $$
  WITH normal AS (
    SELECT deal_date, price_만원
    FROM sale_records
    WHERE apt_seq = p_apt_seq
      AND size_label = p_size_label
      AND (p_size_label IN ('59', '84') OR ROUND(area) = ROUND(p_area::numeric(6,2)))
      AND cancel_type IS DISTINCT FROM 'O'
      AND floor >= 3
      AND dealing_type = '중개거래'
      AND deal_date < p_before
      AND deal_date >= p_before - 365
  )
  SELECT
    (PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY price_만원)
       FILTER (WHERE deal_date >= p_before - 180))::integer,
    (COUNT(*) FILTER (WHERE deal_date >= p_before - 180))::integer,
    (PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY price_만원))::integer,
    COUNT(*)::integer,
    (SELECT MAX(s.deal_date) FROM sale_records s
      WHERE s.apt_seq = p_apt_seq
        AND s.size_label = p_size_label
        AND (p_size_label IN ('59', '84') OR ROUND(s.area) = ROUND(p_area::numeric(6,2)))
        AND s.cancel_type IS DISTINCT FROM 'O'
        AND s.deal_date < p_before)
  FROM normal;
$$;
