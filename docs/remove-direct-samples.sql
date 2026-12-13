-- 维护脚本：删除 samples 中直连（DIRECT）流量，并重建受影响日期的 daily 聚合。
--
-- 目标库：/srv/nas/clash-monitor/data/monitor.db
-- 判定口径与 app/proxy_filter.py 一致：chains 用 " > " 拼接后取首段（按 > 切、
-- strip、忽略大小写），首段为 DIRECT 或为空即视为直连。
--
-- 执行前（服务运行中也可以，脚本自身会先做 WAL checkpoint）：
--   sqlite3 /srv/nas/clash-monitor/data/monitor.db "PRAGMA wal_checkpoint(TRUNCATE);"
--   sqlite3 /srv/nas/clash-monitor/data/monitor.db \
--     ".backup '/srv/nas/clash-monitor/data/monitor.db.bak-$(date +%Y%m%d)'"
-- 执行：
--   sqlite3 /srv/nas/clash-monitor/data/monitor.db < docs/remove-direct-samples.sql
--
-- 说明：
--   * 建议避开每天 03:00 的聚合任务，且不要在脚本执行期间重启服务。
--   * 脚本按默认 RAW_RETENTION_DAYS=30 只重建最近 29 天（页面 30 天范围）的
--     daily；这些天仍有完整原始样本。更早的 daily 行没有样本可重算，保留不动
--     （页面不会展示），如需一并清理可手工 DELETE。
--   * 若修改过 RAW_RETENTION_DAYS，请把下面的 "-29 days" 改成 (保留天数 - 1)。

PRAGMA wal_checkpoint(TRUNCATE);
PRAGMA busy_timeout = 10000;

-- 允许同一连接内重复执行（sqlite3 CLI 每次执行都是新连接，这里只是兜底）
DROP VIEW IF EXISTS direct_samples;
DROP TABLE IF EXISTS affected_days;

BEGIN IMMEDIATE;

-- 1. 取直连样本（口径与 app/proxy_filter.py 一致）
CREATE TEMP VIEW direct_samples AS
SELECT id, ts, date(ts, 'unixepoch', '+8 hours') AS day
FROM samples
WHERE trim(
        CASE WHEN instr(coalesce(chain, ''), '>') > 0
             THEN substr(coalesce(chain, ''), 1, instr(coalesce(chain, ''), '>') - 1)
             ELSE coalesce(chain, '')
        END
      ) = ''
   OR upper(trim(
        CASE WHEN instr(coalesce(chain, ''), '>') > 0
             THEN substr(coalesce(chain, ''), 1, instr(coalesce(chain, ''), '>') - 1)
             ELSE coalesce(chain, '')
        END
      )) = 'DIRECT';

-- 2. 记录需要重建的日期（最近 29 天内的完整天）
CREATE TEMP TABLE affected_days AS
SELECT DISTINCT day
FROM direct_samples
WHERE day >= date('now', '+8 hours', '-29 days')
  AND day <  date('now', '+8 hours');

SELECT 'direct_samples_to_delete' AS item, COUNT(*) AS n FROM direct_samples;
SELECT 'days_to_reaggregate' AS item, COUNT(*) AS n FROM affected_days;

-- 3. 删除 samples 中的直连行
DELETE FROM samples WHERE id IN (SELECT id FROM direct_samples);

-- 4. 删除受影响日期的 daily 行，再按剩余 samples 重新聚合
--    （聚合口径与 app/main.py 的 Aggregator 相同）
DELETE FROM daily WHERE day IN (SELECT day FROM affected_days);

INSERT INTO daily (client_ip, host, day, up, down)
SELECT coalesce(client_ip, ''), coalesce(host, ''),
       date(ts, 'unixepoch', '+8 hours') AS day,
       SUM(up), SUM(down)
FROM samples
WHERE date(ts, 'unixepoch', '+8 hours') IN (SELECT day FROM affected_days)
GROUP BY day, coalesce(client_ip, ''), coalesce(host, '');

COMMIT;

-- 5. 校验：应返回 0
SELECT 'remaining_direct_samples' AS item, COUNT(*) AS n FROM direct_samples;
