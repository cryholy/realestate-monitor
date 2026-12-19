-- 성남 분당구를 수집 대상에 추가 (collector.py DISTRICT_LAWD_CDS와 짝).
-- 구 이름 조인(/rem-trend 구별 블록, v_complexes)이 분당 거래를 보려면 이 행이 있어야 한다.
INSERT INTO districts (sgg_cd, name) VALUES ('41135', '분당')
ON CONFLICT (sgg_cd) DO UPDATE SET name = EXCLUDED.name;
