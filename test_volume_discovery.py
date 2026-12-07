"""分卷桶识别测试

背景（2026-12-07 线上事故）:
  主桶满 950 后，organizer 只看 folder_map（里面只有主桶）就判断"没有分卷"，
  于是新建了一个同名分卷桶，并把旧分卷里的视频整体又搬了一遍，
  线上出现两个 tmp_生活娱乐_2 / tmp_知识科普_2。

修复: _find_existing_volumes() 从线上收藏夹列表里认领 X_2 / X_3 分卷。
"""

import asyncio

from models import BiliFolder
from organizer import BiliOrganizer


class _FakeCrawler:
    def __init__(self, folders):
        self._folders = folders

    async def get_created_folders(self):
        return self._folders


def _folder(fid: int, title: str) -> BiliFolder:
    return BiliFolder(id=fid, title=title)


def _org(folders) -> BiliOrganizer:
    org = BiliOrganizer.__new__(BiliOrganizer)  # 跳过 __init__，只测该方法
    org.crawler = _FakeCrawler(folders)
    return org


def test_find_existing_volumes():
    org = _org([
        _folder(1, "tmp_生活娱乐"),
        _folder(2, "tmp_生活娱乐_2"),
        _folder(3, "tmp_生活娱乐_3"),
        _folder(4, "tmp_知识科普_2"),
        _folder(5, "tmp_生活娱乐_2_old"),   # 不符合命名规则
        _folder(6, "tmp_生活娱乐X"),        # 不符合命名规则
        _folder(7, "其他收藏夹"),
    ])
    folder_map = {}
    ids = asyncio.run(org._find_existing_volumes("tmp_生活娱乐", folder_map))

    assert ids == [2, 3]
    assert folder_map == {"tmp_生活娱乐_2": 2, "tmp_生活娱乐_3": 3}


def test_find_existing_volumes_duplicate_titles():
    """同名分卷有多份时全部返回，folder_map 保留先出现的"""
    org = _org([
        _folder(2, "tmp_知识科普_2"),
        _folder(9, "tmp_知识科普_2"),
    ])
    folder_map = {}
    ids = asyncio.run(org._find_existing_volumes("tmp_知识科普", folder_map))

    assert ids == [2, 9]
    assert folder_map["tmp_知识科普_2"] == 2


def test_find_existing_volumes_none():
    org = _org([_folder(1, "tmp_播客访谈")])
    folder_map = {}
    assert asyncio.run(org._find_existing_volumes("tmp_播客访谈", folder_map)) == []
    assert folder_map == {}


def test_find_existing_volumes_api_failure():
    class _BrokenCrawler:
        async def get_created_folders(self):
            raise RuntimeError("412")

    org = BiliOrganizer.__new__(BiliOrganizer)
    org.crawler = _BrokenCrawler()
    folder_map = {}
    assert asyncio.run(org._find_existing_volumes("tmp_生活娱乐", folder_map)) == []
