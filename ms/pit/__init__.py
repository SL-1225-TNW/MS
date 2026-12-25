"""MS M2 时点正确（Point-in-Time）本地研究数据库。

独立新库（schema v1），位于 gitignored 的 data/pit/；不修改 ms/quotes 与 VOL20-v1 的任何表。
研究读取唯一入口为 PitStore.query_as_of(..., known_at=...) 及其强制 known_at 的派生方法。
"""
from .schema import SCHEMA_VERSION
from .store import PitStore

__all__ = ['PitStore', 'SCHEMA_VERSION']
