"""试跳录像的落盘与校验。

设计要点（对应需求“新片存好并可回看后才生效；中断/失败继续用原片”）：

- 上传请求先把字节流写到 ``MEDIA_DIR/.staging/<uuid>.part``，
  边收边算 SHA-256；此阶段不碰数据库写事务，传输期间其它请求照常。
- 收完整后做纯标准库 MP4 容器校验（顶层盒结构完整、含 ``ftyp`` 与
  ``moov``），拒收伪装成 .mp4 的文本或被截断的文件。
- 路由在 ``BEGIN IMMEDIATE`` 事务内再次核对场次令牌与笔号，
  然后把暂存文件 ``os.replace`` 到 ``MEDIA_DIR/<meet_uuid>/<seq>-<rand>.mp4``
  （同一文件系统，原子改名），最后才更新数据库指针并提交。
  指针切换前任何失败都不会影响原片；提交后再尽力删除旧文件。
"""

from __future__ import annotations

import hashlib
import os
import struct
import uuid

# 小于 1 KiB 的“MP4”基本不可能是真实录像
MIN_VIDEO_BYTES = 1024

# 单次读取块大小
_CHUNK = 1024 * 1024


class VideoError(Exception):
    """录像文件不合法或保存失败（消息可直接展示给裁判）。"""


def staging_dir(media_dir):
    path = os.path.join(media_dir, ".staging")
    os.makedirs(path, exist_ok=True)
    return path


def clean_staging(media_dir):
    """进程启动时清理上次异常退出残留的暂存分片。"""
    path = os.path.join(media_dir, ".staging")
    if not os.path.isdir(path):
        return
    for name in os.listdir(path):
        try:
            os.unlink(os.path.join(path, name))
        except OSError:
            pass


def save_staging(file_storage, media_dir):
    """把 Werkzeug 上传文件流式落盘到暂存区并校验。

    返回 ``(staging_path, size, sha256_hex)``；
    校验失败抛 :class:`VideoError`（暂存文件已清理）。
    """
    path = os.path.join(staging_dir(media_dir), ".%s.part" % uuid.uuid4().hex)
    digest = hashlib.sha256()
    size = 0
    try:
        with open(path, "wb") as out:
            stream = file_storage.stream
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        _quiet_unlink(path)
        raise

    if size < MIN_VIDEO_BYTES:
        _quiet_unlink(path)
        raise VideoError(
            "文件只有 %d 字节，不是可播放的 MP4 录像（至少 %d 字节）"
            % (size, MIN_VIDEO_BYTES)
        )
    try:
        validate_mp4(path)
    except VideoError:
        _quiet_unlink(path)
        raise
    return path, size, digest.hexdigest()


def validate_mp4(path):
    """校验 MP4/ISO-BMFF 顶层盒结构。

    必须以 ``ftyp`` 盒开头、包含索引盒 ``moov``，且所有声明的盒长度
    都不超出文件末尾——截断的上传会在这里被发现。
    """
    found = set()
    first_type = None
    with open(path, "rb") as f:
        total = os.fstat(f.fileno()).st_size
        offset = 0
        while offset + 8 <= total:
            f.seek(offset)
            header = f.read(8)
            if len(header) < 8:
                raise VideoError("MP4 盒头不完整，文件可能已损坏或未传完")
            box_size, box_type = struct.unpack(">I4s", header)
            header_len = 8
            if box_size == 1:  # 64 位 largesize
                ext = f.read(8)
                if len(ext) < 8:
                    raise VideoError("MP4 64 位盒头不完整")
                box_size = struct.unpack(">Q", ext)[0]
                header_len = 16
            elif box_size == 0:  # 盒延伸到文件末尾
                box_size = total - offset

            try:
                btype = box_type.decode("latin-1")
            except UnicodeDecodeError:
                btype = repr(box_type)

            if box_size < header_len or offset + box_size > total:
                raise VideoError(
                    "MP4 盒「%s」长度越界（声明 %d 字节，文件仅 %d 字节），"
                    "文件可能被截断" % (btype, box_size, total)
                )
            if first_type is None:
                first_type = btype
            found.add(btype)
            offset += box_size

    if first_type != "ftyp":
        raise VideoError(
            "不是有效的 MP4 文件：开头盒应为 ftyp，实际是「%s」"
            % (first_type or "空")
        )
    if "moov" not in found:
        raise VideoError(
            "MP4 缺少 moov 索引盒，浏览器无法播放（文件可能未传输完整，"
            "或不是 MP4 封装）"
        )
    return True


def final_rel_path(meet_uuid, seq):
    """生成最终录像相对 MEDIA_DIR 的路径（文件名含随机段，换片不覆盖旧文件）。"""
    return "%s/%d-%s.mp4" % (meet_uuid, seq, uuid.uuid4().hex[:12])


def resolve_inside(media_dir, rel_name):
    """把数据库里的相对路径解析为绝对路径，并防止目录穿越。

    返回绝对路径；若越界或不是普通文件返回 None。
    """
    base = os.path.realpath(media_dir)
    abs_path = os.path.realpath(os.path.join(base, rel_name))
    if abs_path != base and not abs_path.startswith(base + os.sep):
        return None
    if not os.path.isfile(abs_path):
        return None
    return abs_path


def _quiet_unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass
