-- 테스트용 소형 데이터. 실제 Olist 데이터의 함정을 그대로 재현한다.
--  * 고객 u1은 customer_id가 2개(c1, c4) → customer_id로 세면 고객 수가 부풀려짐
--  * 주문 o2는 결제 2건(바우처+카드) → order_items와 바로 JOIN하면 매출이 중복 집계됨
--  * 주문 o1은 리뷰 2건
--  * 주문 o3은 취소 주문 → 매출에서 제외해야 함
--  * 상품 p3의 카테고리(pc_gamer)는 영어 번역이 없음
-- 올바른 매출(취소 제외) = 100 + 50 + 200 + 30 = 380

INSERT INTO customers VALUES
    ('c1', 'u1', '01000', 'sao paulo', 'SP'),
    ('c2', 'u2', '20000', 'rio de janeiro', 'RJ'),
    ('c3', 'u3', '30000', 'belo horizonte', 'MG'),
    ('c4', 'u1', '01000', 'sao paulo', 'SP');

INSERT INTO sellers VALUES
    ('s1', '01000', 'sao paulo', 'SP'),
    ('s2', '20000', 'rio de janeiro', 'RJ');

INSERT INTO products VALUES
    ('p1', 'beleza_saude', 30, 200, 2, 300, 20, 10, 10),
    ('p2', 'informatica_acessorios', 40, 500, 1, 800, 30, 10, 20),
    ('p3', 'pc_gamer', 25, 300, 3, 2000, 40, 20, 30);

INSERT INTO category_translation VALUES
    ('beleza_saude', 'health_beauty'),
    ('informatica_acessorios', 'computers_accessories');

INSERT INTO orders VALUES
    ('o1', 'c1', 'delivered', '2017-01-10 10:00:00', '2017-01-10 10:10:00', '2017-01-11 09:00:00', '2017-01-15 14:00:00', '2017-01-20 00:00:00'),
    ('o2', 'c2', 'delivered', '2017-01-20 12:00:00', '2017-01-20 12:30:00', '2017-01-22 09:00:00', '2017-02-05 18:00:00', '2017-02-01 00:00:00'),
    ('o3', 'c3', 'canceled',  '2017-02-03 09:00:00', '2017-02-03 09:05:00', NULL, NULL, '2017-02-20 00:00:00'),
    ('o4', 'c4', 'delivered', '2017-02-14 15:00:00', '2017-02-14 15:20:00', '2017-02-15 10:00:00', '2017-02-20 11:00:00', '2017-02-25 00:00:00');

INSERT INTO order_items VALUES
    ('o1', 1, 'p1', 's1', '2017-01-12 00:00:00', 100.0, 10.0),
    ('o1', 2, 'p2', 's2', '2017-01-12 00:00:00', 50.0, 5.0),
    ('o2', 1, 'p2', 's2', '2017-01-23 00:00:00', 200.0, 20.0),
    ('o3', 1, 'p1', 's1', '2017-02-05 00:00:00', 80.0, 8.0),
    ('o4', 1, 'p3', 's1', '2017-02-16 00:00:00', 30.0, 3.0);

INSERT INTO order_payments VALUES
    ('o1', 1, 'credit_card', 3, 165.0),
    ('o2', 1, 'voucher', 1, 20.0),
    ('o2', 2, 'credit_card', 1, 200.0),
    ('o3', 1, 'boleto', 1, 88.0),
    ('o4', 1, 'credit_card', 1, 33.0);

INSERT INTO order_reviews VALUES
    ('r1', 'o1', 5, NULL, 'otimo', '2017-01-16 00:00:00', '2017-01-17 10:00:00'),
    ('r2', 'o1', 4, NULL, NULL, '2017-01-16 00:00:00', '2017-01-18 10:00:00'),
    ('r3', 'o2', 2, 'atraso', 'chegou tarde', '2017-02-06 00:00:00', '2017-02-07 10:00:00'),
    ('r4', 'o4', 5, NULL, NULL, '2017-02-21 00:00:00', '2017-02-22 10:00:00');
