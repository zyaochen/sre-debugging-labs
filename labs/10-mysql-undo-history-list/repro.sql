-- Schema & deterministic seed data for Lab 10 (InnoDB Undo History List inflation).
DROP TABLE IF EXISTS orders;

CREATE TABLE orders (
  id BIGINT NOT NULL AUTO_INCREMENT,
  user_id INT NOT NULL,
  status TINYINT NOT NULL,
  amount INT NOT NULL,
  payload VARCHAR(255) NOT NULL,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_user_status (user_id, status)
) ENGINE=InnoDB;

SET SESSION cte_max_recursion_depth = 20000;

INSERT INTO orders (user_id, status, amount, payload)
WITH RECURSIVE seq(n) AS (
  SELECT 1
  UNION ALL
  SELECT n + 1 FROM seq WHERE n < 10000
)
SELECT
  (n % 100) + 1 AS user_id,
  (n % 3) AS status,
  (n * 17) % 1000 AS amount,
  REPEAT('a', 180) AS payload
FROM seq;

ANALYZE TABLE orders;
