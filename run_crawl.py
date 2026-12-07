"""一次性爬取脚本 - 顺序爬取收藏夹视频列表 + 补充视频详情(tid/tags)

支持断点续爬：
  - 收藏夹列表爬取：通过 SKIP_FOLDER_IDS 跳过已完成的收藏夹
  - 视频详情补充：通过检查已有 videos.csv 中的 bvid 跳过已获取详情的视频

数据来源：
  1. 收藏夹列表 API (/x/v3/fav/resource/list) → 基础信息(标题/UP主/时间等)
  2. 视频详情 API (/x/web-interface/view) → tid/tname/tags 等分区标签信息
"""
import asyncio
import json
import sys
import os
import time

if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')

sys.path.insert(0, os.path.dirname(__file__))

from pathlib import Path
from config import BiliConfig
from crawler import BiliCrawler
from models import BiliVideo, BiliUP


# 已经爬完的收藏夹ID（如果中途失败，把已完成的加到这里跳过）
SKIP_FOLDER_IDS = set()

# 详情请求由 crawler.read_limiter 统一限速（GET 2/s），无需额外 sleep

# 每 N 条保存一次CSV（断点续爬保护）
SAVE_INTERVAL = 50


def video_from_record(rec: dict, folder_id: int, folder_title: str) -> BiliVideo:
    """把已有的 CSV 记录还原成 BiliVideo（复用/保底恢复共用）"""
    def as_int(key, default=0):
        val = rec.get(key, default)
        try:
            return int(val)
        except (ValueError, TypeError):
            return default

    return BiliVideo(
        id=as_int("avid"),
        bvid=str(rec.get("bvid", "") or ""),
        title=str(rec.get("title", "") or ""),
        fav_time=as_int("fav_time"),
        attr=as_int("attr"),
        upper=BiliUP(mid=as_int("up_mid"), name=str(rec.get("up_name", "") or "")),
        source_folder_id=folder_id,
        source_folder_title=folder_title,
    )


def load_existing_records(csv_path: str) -> dict:
    """从已有的 videos.csv 加载记录，返回 {bvid: record_dict} 用于断点续爬"""
    if not Path(csv_path).exists():
        return {}
    import pandas as pd
    try:
        df = pd.read_csv(csv_path, dtype={"up_mid": "Int64"})
        records = {}
        for _, row in df.iterrows():
            bvid = str(row.get("bvid", "") or "")
            if bvid:
                records[bvid] = row.to_dict()
        print(f"[续爬] 从已有 CSV 加载 {len(records)} 条记录（将跳过详情获取）")
        return records
    except Exception as e:
        print(f"[续爬] 加载已有 CSV 失败: {e}，将从头开始")
        return {}


def build_record(video: BiliVideo, detail: dict) -> dict:
    """合并列表信息和详情信息，构造完整 record"""
    return {
        "bvid": video.bvid,
        "avid": str(video.id),
        "title": detail.get("title", video.title),
        "intro": detail.get("desc", video.intro),
        "up_mid": str(detail.get("owner_mid", video.upper.mid)),
        "up_name": detail.get("owner_name", video.upper.name),
        "duration_sec": str(detail.get("duration", video.duration)),
        "page_count": str(detail.get("videos", video.page)),
        "view_count": str(detail.get("stat_view", video.view_count)),
        "danmaku_count": str(detail.get("stat_danmaku", video.danmaku_count)),
        "collect_count": str(detail.get("stat_favorite", video.collect_count)),
        "pubtime": str(detail.get("pubdate", video.pubtime)),
        "fav_time": str(video.fav_time),
        "is_valid": "True" if video.is_valid else "False",
        "attr": str(video.attr),
        "source_folder_id": str(video.source_folder_id),
        "source_folder_title": video.source_folder_title,
        "url": f"https://www.bilibili.com/video/{video.bvid}",
        "tags": detail.get("tags", ""),
        "tid": str(detail.get("tid", "")),
        "tname": detail.get("tname", ""),
        "tid_v2": str(detail.get("tid_v2", "")),
        "tname_v2": detail.get("tname_v2", ""),
        "parent_tid": str(detail.get("tid_v2", "")),
        "parent_name": "",
    }


def save_records_to_csv(records: list, csv_path: str):
    """保存 records 到 CSV"""
    import pandas as pd
    df = pd.DataFrame(records)
    csv_path_obj = Path(csv_path)
    csv_path_obj.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(csv_path_obj, index=False, encoding="utf-8-sig")


async def main():
    config = BiliConfig()
    crawler = BiliCrawler(config)

    csv_path = Path(config.OUTPUT_DIR) / "videos.csv"

    try:
        # 提前加载已有 CSV：既用于详情断点续爬，也用于"收藏夹没变就跳过重列"
        existing_records = load_existing_records(str(csv_path))
        existing_by_folder: dict[int, list[dict]] = {}
        for rec in existing_records.values():
            fid = str(rec.get("source_folder_id", "") or "")
            if fid.isdigit() and int(fid) > 0:
                existing_by_folder.setdefault(int(fid), []).append(rec)

        # === Step 1: 获取tmp收藏夹列表 ===
        print("\n=== Step 1: 获取tmp收藏夹列表 ===")
        tmp_folders = await crawler.get_tmp_folders()
        print(f"找到 {len(tmp_folders)} 个tmp收藏夹:")
        total_expected = 0
        for f in tmp_folders:
            skip = " [SKIP]" if f.id in SKIP_FOLDER_IDS else ""
            print(f"  {f.title} ({f.media_count} 条){skip}")
            if f.id not in SKIP_FOLDER_IDS:
                total_expected += f.media_count
        print(f"预计需爬取 {total_expected} 条视频")

        # === Step 2: 逐个爬取收藏夹视频列表 ===
        print(f"\n=== Step 2: 爬取收藏夹视频列表 ===")
        all_videos = []
        reused_folders = 0
        crawl_failed = False
        ids_by_folder: dict[int, list] = {}
        for i, folder in enumerate(tmp_folders):
            if folder.id in SKIP_FOLDER_IDS:
                print(f"\n--- 跳过: {folder.title} ---")
                continue

            # 先用 ids 接口（单次请求）对比：id 集合与 CSV 完全一致就不逐页重列
            ids = await crawler.get_folder_video_ids(folder.id, use_cache=False)
            ids_by_folder[folder.id] = ids
            if folder.id in existing_by_folder:
                csv_recs = existing_by_folder[folder.id]
                if ids is not None:
                    live_ids = {it["id"] for it in ids if "id" in it}
                    csv_ids = {
                        int(r["avid"]) for r in csv_recs
                        if str(r.get("avid", "")).strip().isdigit()
                    }
                    # 只认 id 集合相等。不能用 len(ids)==media_count 判断——
                    # media_count 含列表接口不返回的失效视频，那个条件会让复用几乎永不生效。
                    if live_ids and live_ids == csv_ids:
                        print(f"\n--- [{i+1}/{len(tmp_folders)}] 未变化: {folder.title} "
                              f"({len(csv_recs)} 条)，复用 CSV ---")
                        for r in csv_recs:
                            all_videos.append(video_from_record(r, folder.id, folder.title))
                        reused_folders += 1
                        continue

            print(f"\n--- [{i+1}/{len(tmp_folders)}] 爬取: {folder.title} ({folder.media_count}条) ---")
            try:
                videos = await crawler.get_folder_videos(folder.id)
            except Exception as e:
                print(f"  ✗ 失败: {e}")
                crawl_failed = True
                break

            # 条数校验：B站 media_count 与实得差异超过 2%（且>2条）视为残缺，重试整夹一次
            expected = folder.media_count or 0
            tolerance = max(2, int(expected * 0.02))
            if expected and len(videos) < expected - tolerance:
                print(f"  ⚠ 条数异常: 期望 {expected}，实得 {len(videos)}，重试整夹...")
                try:
                    videos = await crawler.get_folder_videos(folder.id)
                except Exception as e:
                    print(f"  ✗ 重试失败: {e}")
                    crawl_failed = True
                    break
                if len(videos) < expected - tolerance:
                    print(f"  ✗ 仍不完整: 期望 {expected}，实得 {len(videos)}，中止（不写 CSV）")
                    crawl_failed = True
                    break

            folder.videos = videos
            all_videos.extend(videos)
            print(f"  ✓ 完成: {len(videos)} 条")

        if crawl_failed:
            print("\n[ABORT] 有收藏夹爬取不完整，已中止；videos.csv 未改动，请稍后重跑")
            return

        # 列表接口会漏返部分视频（失效/限流），但 ids 接口能拿到完整avid集合。
        # 这些视频在B站收藏夹里确实存在，不能因为列表漏返就从 CSV 里删掉。
        listed_bvids = {v.bvid for v in all_videos}
        restored = 0
        for fid, ids in ids_by_folder.items():
            if not ids:
                continue
            live_avids = {it["id"] for it in ids if "id" in it}
            folder_title = next((f.title for f in tmp_folders if f.id == fid), "")
            for rec in existing_by_folder.get(fid, []):
                bvid = str(rec.get("bvid", "") or "")
                if bvid in listed_bvids:
                    continue
                try:
                    avid = int(rec.get("avid", 0))
                except (ValueError, TypeError):
                    continue
                if avid in live_avids:
                    all_videos.append(video_from_record(rec, fid, folder_title))
                    listed_bvids.add(bvid)
                    restored += 1
        if restored:
            print(f"[保底] 列表接口漏返、按 ids 恢复 {restored} 条")

        if reused_folders:
            print(f"\n[复用] {reused_folders} 个收藏夹未变化，直接复用 CSV 记录")

        if not all_videos:
            print("未爬取到任何数据")
            return

        valid_count = sum(1 for v in all_videos if v.is_valid)
        print(f"\n列表爬取完成: 共 {len(all_videos)} 条 (有效 {valid_count} 条)")

        # === Step 3: 补充视频详情(tid/tags) ===
        print(f"\n=== Step 3: 补充视频详情 ===")

        existing_bvids = set(existing_records.keys())

        # 统计需要获取详情的视频
        need_detail = [v for v in all_videos if v.bvid and v.bvid not in existing_bvids]
        already_done = len(all_videos) - len(need_detail)
        print(f"  已有详情: {already_done} 条 | 需获取: {len(need_detail)} 条")
        print(f"  预计耗时: {len(need_detail) * 2 / 2 / 60:.1f} 分钟（每条 2 次 GET，按 2/s 估算）")

        # 合并已有记录和新记录
        all_records = []
        # 先添加已有记录（保持顺序）
        # 注意：source_folder_id / source_folder_title / fav_time / is_valid
        # 以本次列表爬取的实时归属为准，避免旧记录的过期源信息
        # （例如视频已从稍后再看落入某桶，但旧记录仍标记为稍后再看）
        for v in all_videos:
            if v.bvid in existing_records:
                rec = dict(existing_records[v.bvid])
                rec["source_folder_id"] = str(v.source_folder_id)
                rec["source_folder_title"] = v.source_folder_title
                rec["fav_time"] = str(v.fav_time)
                rec["is_valid"] = "True" if v.is_valid else "False"
                all_records.append(rec)

        # 逐个获取详情
        enriched = 0
        failed = 0
        total = len(need_detail)
        start_time = time.time()

        for i, video in enumerate(need_detail, 1):
            if not video.bvid:
                continue
            try:
                detail = await crawler.get_video_detail(video.bvid)
                if detail:
                    record = build_record(video, detail)
                    all_records.append(record)
                    enriched += 1
                else:
                    # 详情获取失败，用列表信息构造空详情记录
                    record = build_record(video, {})
                    all_records.append(record)
                    failed += 1
                    print(f"  [WARN] {video.bvid} 详情获取失败，使用基础信息")
            except Exception as e:
                # 异常时用列表信息构造空详情记录
                record = build_record(video, {})
                all_records.append(record)
                failed += 1
                if "412" in str(e) or "风控" in str(e):
                    print(f"  [412] 触发风控，等待 60s 后继续...")
                    await asyncio.sleep(60)
                else:
                    print(f"  [WARN] {video.bvid}: {e}")

            # 进度显示
            if i % 10 == 0 or i == total:
                elapsed = time.time() - start_time
                rate = i / elapsed if elapsed > 0 else 0
                eta = (total - i) / rate if rate > 0 else 0
                print(f"  进度: {i}/{total} (成功 {enriched} 失败 {failed}) "
                      f"速率 {rate:.1f}条/s 预计剩余 {eta/60:.1f} 分钟")

            # 定期保存（断点续爬保护）
            if i % SAVE_INTERVAL == 0:
                save_records_to_csv(all_records, str(csv_path))
                print(f"  [保存] 已保存 {len(all_records)} 条到 videos.csv")


        # 列表接口会漏返少量视频（B站仍把它们算在 media_count/ids 里）。
        # 按 ids 接口补齐这些视频的详情，否则 CSV 永远比 ids 少几条，
        # 下次既触发不了"未变化复用"，也会让分类计划少视频。
        missing_from_list = []
        for fid, ids in ids_by_folder.items():
            if not ids:
                continue
            listed_avids = {v.id for v in all_videos if v.source_folder_id == fid}
            folder_title = next((f.title for f in tmp_folders if f.id == fid), "")
            for item in ids:
                avid = item.get("id")
                bvid = str(item.get("bvid", "") or "")
                if not avid or avid in listed_avids or not bvid:
                    continue
                base = BiliVideo(
                    id=avid,
                    bvid=bvid,
                    source_folder_id=fid,
                    source_folder_title=folder_title,
                )
                try:
                    detail = await crawler.get_video_detail(bvid)
                except Exception as e:
                    print(f"  [WARN] 补捞 {bvid} 详情失败: {e}")
                    detail = {}
                missing_from_list.append(build_record(base, detail or {}))

        if missing_from_list:
            print(f"[补捞] 列表漏返、按 ids 接口补齐 {len(missing_from_list)} 条")
            all_records.extend(missing_from_list)

        # === Step 4: 导出最终数据 ===
        print(f"\n=== Step 4: 导出数据 ===")
        save_records_to_csv(all_records, str(csv_path))
        print(f"  [OK] 已导出 {len(all_records)} 条到 {csv_path}")

        # 导出收藏夹列表
        crawler.export_folders_json(tmp_folders)

        # 统计
        print(f"\n=== 爬取完成 ===")
        print(f"总计: {len(all_records)} 条")
        print(f"详情成功: {enriched} 条 | 失败: {failed} 条")

        # 检查 tid 覆盖率
        has_tid = sum(1 for r in all_records if str(r.get("tid", "")).strip() and str(r.get("tid", "")) != "0")
        has_tags = sum(1 for r in all_records if str(r.get("tags", "")).strip())
        print(f"tid 覆盖率: {has_tid}/{len(all_records)} ({has_tid/len(all_records)*100:.1f}%)")
        print(f"tags 覆盖率: {has_tags}/{len(all_records)} ({has_tags/len(all_records)*100:.1f}%)")

        # 分析
        all_videos_final = []
        from classifier import enrich_video_from_csv
        for r in all_records:
            v = BiliVideo(
                bvid=str(r.get("bvid", "")),
                id=int(r.get("avid", 0) or 0),
                title=str(r.get("title", "")),
                upper=BiliUP(
                    mid=int(r.get("up_mid", 0) or 0),
                    name=str(r.get("up_name", "")),
                ),
            )
            enrich_video_from_csv(v, r)
            all_videos_final.append(v)

        analysis = BiliCrawler.analyze_videos(all_videos_final)
        print(f"\n=== 数据分析 ===")
        print(f"UP主数量: {analysis['unique_ups']}")

        print(f"\nTOP 30 UP主:")
        for i, (up, count) in enumerate(analysis["up_ranking"][:30], 1):
            pct = count / max(analysis['total'], 1) * 100
            print(f"  {i:2d}. {up}: {count} ({pct:.1f}%)")

        print(f"\n收藏夹分布:")
        for folder, count in analysis["folder_distribution"]:
            print(f"  {folder}: {count}")

    except Exception as e:
        print(f"\n[ERROR] {e}")
        import traceback
        traceback.print_exc()
    finally:
        await crawler.close()


if __name__ == "__main__":
    asyncio.run(main())
