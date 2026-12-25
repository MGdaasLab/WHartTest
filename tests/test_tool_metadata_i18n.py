import re

from wharttest_ai.builtin_tools import list_builtin_tool_metadata

CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def test_builtin_tool_metadata_has_english_display_fields() -> None:
    items = list_builtin_tool_metadata()
    assert items
    for item in items:
        name = item.get("name") or item.get("key")
        description_en = item.get("descriptionEn")
        assert isinstance(description_en, str) and description_en.strip(), name
        assert not CJK_RE.search(description_en), name
        if item.get("label"):
            label_en = item.get("labelEn")
            assert isinstance(label_en, str) and label_en.strip(), name
            assert not CJK_RE.search(label_en), name
