from omem.state import InMemoryRunStore
from omem.state.run_store import SQLiteRunStore

from .run_store_conformance import RunStoreConformance


class TestInMemoryRunStore(RunStoreConformance):
    def make_store(self, tmp_path):
        return InMemoryRunStore()


class TestSQLiteRunStore(RunStoreConformance):
    persistent = True

    def make_store(self, tmp_path):
        return SQLiteRunStore(str(tmp_path / "conf.db"))

    def reopen(self, store, tmp_path):
        return SQLiteRunStore(str(tmp_path / "conf.db"))
