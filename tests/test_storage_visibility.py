import pytest
from command_center_fast import _measure_files


def test_storage(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    def query(q, args):
        more = not args["after"]
        rows = [{"id":"a","originalSource":{"fileSize":22},"image":{"url":"a_personalize_back_test.png"}}]
        if not more:
            rows += [{"id":"b","originalFileSize":8},{"id":"c"},{"id":"d","originalSource":{"filesize":5}}]
        return {"files":{"nodes":rows,"pageInfo":{"hasNextPage":more,"endCursor":"a"}}}
    data = _measure_files(query)
    assert (data["bytes"],data["files"],data["unknown"],data["personalized"]) == (35,4,1,1)


def test_bad_cursor():
    with pytest.raises(RuntimeError):
        _measure_files(lambda *_: {"files":{"nodes":[],"pageInfo":{"hasNextPage":True,"endCursor":None}}})
