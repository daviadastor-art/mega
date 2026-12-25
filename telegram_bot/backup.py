"""Database backup generation and Telegram delivery helpers."""
from __future__ import annotations

import asyncio
import gzip
import html
import json
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile
from psycopg2 import connect

from config import settings

logger = logging.getLogger(__name__)
BACKUP_CHANNEL_ID = str(getattr(settings, "BACKUP_CHANNEL_ID", "-1006066131806"))
BACKUP_LOCK = asyncio.Lock()


def _backup_name() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"mega_database_backup_{stamp}.sql.gz"


def _format_value(value) -> str:
    """Serialize any column value to a portable SQL literal."""
    if value is None:
        return 'NULL'
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, (int, Decimal, float)):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo:
            return f"'{value.isoformat()}'::timestamptz"
        return f"'{value.isoformat()}'::timestamp"
    if isinstance(value, memoryview):
        return f"'{bytes(value).hex()}'::bytea"
    if isinstance(value, (dict, list)):
        return "'" + json.dumps(value, ensure_ascii=False).replace("'", "''") + "'::jsonb"
    if isinstance(value, (bytes, bytearray)):
        return f"'{bytes(value).hex()}'::bytea"
    if isinstance(value, (uuid.UUID,)):
        return f"'{value}'::uuid"
    try:
        return "'" + str(value).replace("'", "''") + "'"
    except Exception:
        return 'NULL'


def _portable_sql_dump(database_url: str, sql_path: Path) -> None:
    """Fallback dump using psycopg2 when the PostgreSQL CLI is unavailable."""
    connection = connect(database_url)
    try:
        with connection.cursor() as cursor, sql_path.open("w", encoding="utf-8") as output:
            output.write("-- Mega portable database backup\nBEGIN;\n")
            cursor.execute("""
                SELECT table_schema, table_name
                FROM information_schema.tables
                WHERE table_type = 'BASE TABLE'
                  AND table_schema NOT IN ('pg_catalog', 'information_schema')
                ORDER BY table_schema, table_name
            """)
            tables = cursor.fetchall()
            cursor.execute("""
                SELECT sequencename FROM pg_sequences
                WHERE schemaname = 'public'
                ORDER BY sequencename
            """)
            sequences = [row[0] for row in cursor.fetchall()]
            output.write("\n-- Sequences\n")
            for seq_name in sequences:
                quoted_seq = '"' + seq_name.replace('"', '""') + '"'
                output.write(f"CREATE SEQUENCE IF NOT EXISTS \"public\".{quoted_seq} AS bigint START WITH 1;\n")
            for schema, table in tables:
                qualified = f'"{schema.replace(chr(34), chr(34) * 2)}"."{table.replace(chr(34), chr(34) * 2)}"'
                cursor.execute("""
                    SELECT a.attname,
                           pg_catalog.format_type(a.atttypid, a.atttypmod),
                           a.attnotnull,
                           pg_catalog.pg_get_expr(d.adbin, d.adrelid)
                    FROM pg_catalog.pg_attribute a
                    JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                    WHERE n.nspname = %s AND c.relname = %s
                      AND a.attnum > 0 AND NOT a.attisdropped
                    ORDER BY a.attnum
                """, (schema, table))
                columns = cursor.fetchall()
                definitions = []
                names = []
                for name, type_name, not_null, default in columns:
                    quoted = '"' + name.replace('"', '""') + '"'
                    names.append(quoted)
                    definition = f"{quoted} {type_name}"
                    if default:
                        definition += f" DEFAULT {default}"
                    if not_null:
                        definition += " NOT NULL"
                    definitions.append(definition)
                output.write(f"DROP TABLE IF EXISTS {qualified} CASCADE;\nCREATE TABLE {qualified} (\n  " + ",\n  ".join(definitions) + "\n);\n")
                cursor.execute(f"SELECT * FROM {qualified}")
                for row in cursor.fetchall():
                    values = ', '.join(_format_value(value) for value in row)
                    output.write(f"INSERT INTO {qualified} ({', '.join(names)}) VALUES ({values});\n")
            cursor.execute("""
                SELECT sequencename FROM pg_sequences
                WHERE schemaname = 'public'
                ORDER BY sequencename
            """)
            output.write("\n-- Sequences\n")
            for (seq_name,) in cursor.fetchall():
                quoted_seq = '"' + seq_name.replace('"', '""') + '"'
                output.write(f"CREATE SEQUENCE IF NOT EXISTS \"public\".{quoted_seq} AS bigint START WITH 1;\n")
            cursor.execute("""
                SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE connamespace = 'public'::regnamespace
                  AND contype IN ('p', 'u', 'f', 'c')
                ORDER BY CASE contype WHEN 'p' THEN 0 WHEN 'u' THEN 1 WHEN 'f' THEN 2 ELSE 3 END, conname
            """)
            output.write("\n-- Constraints (restored after data load)\n")
            for table_ref, con_name, constraint_def in cursor.fetchall():
                table_name = table_ref.split(".")[-1]
                output.write(
                    f'ALTER TABLE "public".{table_name} ADD CONSTRAINT '
                    f'"{con_name.replace(chr(34), chr(34) * 2)}" {constraint_def};\n'
                )
            cursor.execute("""
                SELECT indexdef FROM pg_indexes
                WHERE schemaname = 'public'
                  AND indexname NOT IN (
                    SELECT conname FROM pg_constraint
                    WHERE connamespace = 'public'::regnamespace AND conname IS NOT NULL
                  )
                ORDER BY indexname
            """)
            output.write("\n-- Indexes\n")
            for (index_def,) in cursor.fetchall():
                output.write(index_def.rstrip(";\n") + ";\n")
            output.write("\n-- Sequence positions\n")
            for seq_name in sequences:
                quoted_seq = '"' + seq_name.replace('"', '""') + '"'
                output.write(
                    f"SELECT setval('\"public\".{quoted_seq}', "
                    f"GREATEST((SELECT COALESCE(MAX(id), 1) FROM \"public\".\"{seq_name[:-7]}\"), 1), true);\n"
                )
            output.write("COMMIT;\n")
    finally:
        connection.close()


def create_database_backup() -> tuple[str, int]:
    """Create a compressed plain SQL dump containing every database object/data row."""
    database_url = getattr(settings, "DATABASE_URL", None) or os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL غير مضبوط")
    pg_dump = os.getenv("PG_DUMP_PATH") or shutil.which("pg_dump")
    temp_dir = Path(tempfile.mkdtemp(prefix="mega_backup_"))
    sql_path = temp_dir / "database.sql"
    archive_path = temp_dir / _backup_name()
    try:
        if pg_dump:
            command = [
                pg_dump, "--dbname", database_url, "--format=plain",
                "--no-owner", "--no-privileges", "--encoding=UTF8",
                "--file", str(sql_path),
            ]
            result = subprocess.run(command, capture_output=True, text=True, timeout=900)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "pg_dump failed").strip()[-1500:]
                raise RuntimeError(f"فشل pg_dump: {detail}")
        else:
            logger.warning("pg_dump غير موجود؛ سيتم استخدام النسخة المحمولة عبر psycopg2")
            _portable_sql_dump(database_url, sql_path)
        with sql_path.open("rb") as source, gzip.open(archive_path, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target)
        size = archive_path.stat().st_size
        if size <= 0:
            raise RuntimeError("ملف النسخ الناتج فارغ")
        return str(archive_path), size
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def cleanup_backup_file(path: str) -> None:
    path_obj = Path(path)
    shutil.rmtree(path_obj.parent, ignore_errors=True)


def _progress_bar(percent: int, width: int = 20) -> str:
    percent = max(0, min(100, int(percent)))
    filled = round(width * percent / 100)
    return f"[{'█' * filled}{'░' * (width - filled)}] {percent}%"


def progress_text(percent: int, stage: str) -> str:
    return (
        "🗄️ <b>النسخ الاحتياطي لقاعدة البيانات</b>\n\n"
        "⏳ <b>عم نجهّز النسخة ونرسلها بأمان.</b>\n\n"
        f"{_progress_bar(percent)}\n"
        f"🔄 <b>المرحلة:</b> {html.escape(stage)}\n\n"
        "📦 رح تشمل النسخة <b>جميع الجداول والبيانات</b>."
    )


def _sanitize_error(exc: Exception) -> str:
    """Return a short error detail with any connection credentials masked."""
    text = f"{type(exc).__name__}: {exc}"
    database_url = getattr(settings, "DATABASE_URL", None) or os.getenv("DATABASE_URL") or ""
    if database_url:
        text = text.replace(database_url, "postgres://***")
    try:
        from urllib.parse import urlparse
        parsed = urlparse(database_url)
        if parsed.hostname:
            text = text.replace(parsed.hostname, "***")
        if parsed.password:
            text = text.replace(parsed.password, "***")
    except Exception:
        pass
    return text[-400:]


async def run_backup_and_send(bot: Bot, progress_message=None, trigger: str = "يدوي") -> bool:
    """Generate a full dump, send it to the configured channel, and clean temp files."""
    if BACKUP_LOCK.locked():
        if progress_message:
            await progress_message.edit_text(
                "⏳ <b>في نسخة احتياطية قيد التنفيذ حالياً.</b>\n\n"
                "🔔 ناطرين تكتمل العملية الحالية؛ جرّب بعدها مرة تانية.",
                parse_mode="HTML",
            )
        return False
    async with BACKUP_LOCK:
        path = None
        try:
            if progress_message:
                await progress_message.edit_text(progress_text(10, "تجهيز اتصال قاعدة البيانات..."), parse_mode="HTML")
            await asyncio.sleep(0)
            if progress_message:
                await progress_message.edit_text(progress_text(25, "جلب بنية الجداول والبيانات..."), parse_mode="HTML")
            path, size = await asyncio.to_thread(create_database_backup)
            if progress_message:
                await progress_message.edit_text(progress_text(80, "ضغط الملف وتجهيزه للإرسال..."), parse_mode="HTML")
            size_mb = size / (1024 * 1024)
            caption = (
                "✅ <b>اكتملت النسخة الاحتياطية</b>\n\n"
                "🗄️ نسخة كاملة من قاعدة البيانات، جاهزة للحفظ.\n\n"
                f"📅 <b>الوقت:</b> <code>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</code>\n"
                f"📦 <b>الحجم المضغوط:</b> <code>{size_mb:.2f} MB</code>\n"
                f"🔁 <b>المصدر:</b> <code>{html.escape(trigger)}</code>\n\n"
                "📋 تشمل النسخة <b>كل الجداول والبيانات</b>."
            )
            if progress_message:
                await progress_message.edit_text(progress_text(90, "إرسال الملف إلى قناة النسخ..."), parse_mode="HTML")
            await bot.send_document(
                chat_id=BACKUP_CHANNEL_ID,
                document=FSInputFile(path, filename=Path(path).name),
                caption=caption,
                parse_mode="HTML",
            )
            if progress_message:
                await progress_message.edit_text(progress_text(100, "اكتمل النسخ والإرسال بنجاح ✅"), parse_mode="HTML")
            return True
        except Exception as exc:
            logger.error("Database backup failed", exc_info=True)
            if progress_message:
                detail = _sanitize_error(exc)
                try:
                    await progress_message.edit_text(
                        "⚠️ <b>ما اكتمل النسخ الاحتياطي</b>\n\n"
                        f"❌ <b>الخطأ:</b> <code>{html.escape(detail)}</code>\n\n"
                        "🔎 إذا كان الخطأ عن إرسال الملف، تأكد من صلاحية البوت في قناة النسخ.\n"
                        "🔐 تم إخفاء بيانات الاتصال حفاظاً على الأمان.",
                        parse_mode="HTML",
                    )
                except Exception:
                    logger.exception("Failed to report backup error")
            return False
        finally:
            if path:
                cleanup_backup_file(path)
