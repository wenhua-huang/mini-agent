"""test_parser.py — 日志解析器离线单测（纯规则，不调 LLM/网络）。

运行：.venv/bin/python -m pytest apps/logdiag/test_parser.py -v
或直接：.venv/bin/python apps/logdiag/test_parser.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from parser import parse_log, build_search_query  # noqa: E402


class TestParseLog(unittest.TestCase):
    def test_empty_input(self):
        fact = parse_log("")
        self.assertIsNone(fact.exception_type)
        self.assertEqual(fact.raw_length, 0)
        fact2 = parse_log("   \n  ")
        self.assertIsNone(fact2.exception_type)

    def test_oom_heap(self):
        log = """2026-11-25 13:01:22.123 ERROR service-order
java.lang.OutOfMemoryError: Java heap space
\tat com.order.service.PaymentService.process(PaymentService.java:88)
\tat java.base/util.concurrent.ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java:1128)"""
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "OOM 堆内存溢出")
        self.assertEqual(fact.component, "JVM")
        self.assertIsNotNone(fact.first_stack_frame)
        self.assertIn("JVM", fact.components)
        self.assertIn("PaymentService.process (PaymentService.java:88)", fact.first_stack_frame)
        self.assertEqual(fact.time_window[0], "2026-11-25 13:01:22.123")
        self.assertIsNotNone(fact.error_message)
        self.assertIn("OutOfMemoryError", fact.error_message)

    def test_npe(self):
        log = "java.lang.NullPointerException: Cannot invoke \"User.getId()\" because user is null\n\tat com.app.UserController.save(UserController.java:42)"
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "空指针异常 NPE")
        self.assertEqual(fact.component, "应用")
        self.assertIsNotNone(fact.first_stack_frame)
        self.assertIn("UserController.save (UserController.java:42)", fact.first_stack_frame)

    def test_connection_refused(self):
        log = "2026-11-25T10:00:01 Caused by: java.net.ConnectException: Connection refused (Connection refused)\n\tat java.net.PlainSocketImpl.socketConnect"
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "连接被拒绝")
        self.assertIn("网络/下游服务", fact.components)

    def test_mysql_deadlock(self):
        log = """2026-11-25 09:12:33 com.mysql.jdbc.exceptions.jdbc4.MySQLTransactionRollbackException:
Deadlock found when trying to get lock; try restarting transaction"""
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "MySQL 数据库异常")
        self.assertIn("MySQL", fact.components)

    def test_redis_exception(self):
        log = "redis.clients.jedis.exceptions.JedisConnectionException: Could not get a resource from the pool"
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "Redis 异常")
        self.assertIn("Redis", fact.components)

    def test_kafka_rejected(self):
        # Kafka 异常 + 线程池拒绝同时出现，规则表先匹配到的具体类型为主，但组件都应识别
        log = "org.apache.kafka.common.KafkaException: Producer is closed forcefully\njava.util.concurrent.RejectedExecutionException: Task rejected from pool"
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "Kafka 异常")
        self.assertIn("Kafka", fact.components)
        self.assertIn("线程池", fact.components)

    def test_disk_full(self):
        log = "java.io.IOException: No space left on device at FileOutputStream.write"
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "磁盘空间不足")
        self.assertIn("操作系统/存储", fact.components)

    def test_connection_pool_exhausted(self):
        log = "com.zaxxer.hikari.pool.HikariPool$PoolInitializationException: HikariPool-1 - Connection is not available, request timed out after 30000ms"
        fact = parse_log(log)
        self.assertEqual(fact.exception_type, "SQL/连接池异常")
        self.assertTrue(any("MySQL" in c or "数据库连接池" in c for c in fact.components))

    def test_time_window_first_last(self):
        log = "2026-11-25 08:00:00 start\nmiddle\n2026-11-25 09:30:45 end"
        fact = parse_log(log)
        self.assertEqual(fact.time_window, ["2026-11-25 08:00:00", "2026-11-25 09:30:45"])

    def test_build_search_query(self):
        log = "java.lang.OutOfMemoryError: Java heap space"
        fact = parse_log(log)
        q = build_search_query(fact)
        self.assertIn("OOM 堆内存溢出", q)
        self.assertIn("JVM", q)

    def test_unknown_log_still_extracts_component(self):
        # 没有已知异常类，但提到 redis，组件兜底识别应生效
        log = "something weird happened in redis cache layer, latency spike"
        fact = parse_log(log)
        self.assertIsNone(fact.exception_type)
        self.assertIn("Redis", fact.components)


if __name__ == "__main__":
    unittest.main(verbosity=2)
