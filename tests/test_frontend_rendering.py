from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_large_external_lists_are_bounded():
    app = (ROOT / 'static' / 'app.js').read_text(encoding='utf-8')

    assert 'DASHBOARD_EXTERNAL_PREVIEW_LIMIT = 100' in app
    assert 'STR_RENDER_LIMIT = 200' in app
    assert 'groups.external.slice(' in app
    assert 'dataset.renderSignature' in app
    assert 'id="str-search-input"' in app
    assert 'filtered.slice(0, STR_RENDER_LIMIT)' in app
