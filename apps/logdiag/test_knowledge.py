"""test_knowledge.py — 知识库检索离线单测（不调 embedding/网络）。

运行：.venv/bin/python apps/logdiag/test_knowledge.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import knowledge  # noqa: E402

FAKE_KB = [
    {"id": "k1", "category": "OOM 堆内存溢出", "symptom": "java.lang.OutOfMemoryError: Java heap space",
     "root_cause": "堆内存不足或内存泄漏", "fix": "调大 Xmx 并排查泄漏",
     "diagnose_commands": "jmap -histo", "keywords": ["OOM", "OutOfMemoryError", "heap", "内存泄漏"]},
    {"id": "k2", "category": "MySQL 死锁", "symptom": "Deadlock found when trying to get lock",
     "root_cause": "事务加锁顺序不一致形成等待环", "fix": "统一加锁顺序",
     "diagnose_commands": "SHOW ENGINE INNODB STATUS", "keywords": ["MySQL", "deadlock", "死锁", "事务"]},
    {"id": "k3", "category": "Redis 连接异常", "symptom": "JedisConnectionException pool",
     "root_cause": "Redis 不可达或连接池耗尽", "fix": "检查实例与连接池",
     "diagnose_commands": "redis-cli ping", "keywords": ["Redis", "JedisConnectionException", "连接池"]},
]


class TestKeywordRetrieve(unittest.TestCase):
    def test_load_real_kb_valid(self):
        # 真实知识库必须能加载且条目结构完整
        kb = knowledge.load_knowledge_base()
        self.assertGreaterEqual(len(kb), 16)
        for e in kb:
            for field in ("id", "category", "symptom", "root_cause", "fix", "keywords"):
                self.assertIn(field, e, f"{e.get('id')} 缺字段 {field}")

    def test_oom_query_hits_oom_entry_first(self):
        hits = knowledge.keyword_retrieve("OOM 堆内存溢出 OutOfMemoryError JVM", FAKE_KB, k=2)
        self.assertTrue(hits)
        self.assertEqual(hits[0][1]["id"], "k1")

    def test_deadlock_query(self):
        hits = knowledge.keyword_retrieve("MySQL deadlock 死锁 事务", FAKE_KB, k=2)
        ids = [e["id"] for _, e in hits]
        self.assertIn("k2", ids)
        self.assertEqual(ids[0], "k2")

    def test_no_match_returns_empty(self):
        hits = knowledge.keyword_retrieve("完全不相关的内容xyz123", FAKE_KB, k=3)
        self.assertEqual(hits, [])

    def test_keyword_weighted_higher(self):
        # 命中专家 keywords（加权 2）的条目应排在普通文本命中之前
        hits = knowledge.keyword_retrieve("Redis 连接池", FAKE_KB, k=3)
        self.assertEqual(hits[0][1]["id"], "k3")

    def test_retrieve_fusion_without_vector(self):
        # vector_index=None 时纯关键词召回也应正常返回 dict 列表
        result = knowledge.retrieve("OutOfMemoryError heap", kb=FAKE_KB, vector_index=None, k=2)
        self.assertTrue(all(isinstance(e, dict) for e in result))
        self.assertEqual(result[0]["id"], "k1")

    def test_format_context_contains_fields(self):
        ctx = knowledge.format_context(FAKE_KB[:1])
        self.assertIn("OOM 堆内存溢出", ctx)
        self.assertIn("jmap -histo", ctx)
        self.assertIn("案例 1", ctx)

    def test_vector_index_unavailable_degrades(self):
        # 用一个 build 必然失败的索引，验证 available=False 时 retrieve 不报错且有关键词兜底
        idx = knowledge.VectorIndex(FAKE_KB)
        self.assertFalse(idx.available)  # 未 build
        result = knowledge.retrieve("MySQL 死锁 deadlock", kb=FAKE_KB, vector_index=idx, k=2)
        self.assertIn("k2", [e["id"] for e in result])


if __name__ == "__main__":
    unittest.main(verbosity=2)
