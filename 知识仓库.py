#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识仓库 —— 本地优先的「零散知识点」分拣库 + 提问检索。

工作流：
    收件箱（先丢进来） → 分拣（选分类 / 打标签） → 仓库（按分类/标签浏览）
                                                    ↘ 提问（检索 / AI 总结）

存储：
    SQLite（同目录 `知识仓库.db`），无云依赖、无账号。
    所有内容都是你的，随时可「导出 Markdown」整库搬走。

检索：
    标题 + 正文 + 标签 + 分类 的字符 n-gram TF-IDF（对中文友好，不需要分词器），
    再叠加「问题里的关键词是否原样出现」的精确加分。
    可选：用环境变量里的 DeepSeek / OpenAI 兼容接口，优先参考命中资料回答（资料不足时可自主回答/联网搜索）。

用法：
    python 知识仓库.py                       # 图形界面
    python 知识仓库.py --add "标题" --content "内容" --category 技术 --tags python,sqlite
    python 知识仓库.py --import 笔记目录 --category 学习
    python 知识仓库.py --ask "怎么给零散知识分类" --top 8
    python 知识仓库.py --ask "..." --ai       # 检索 + AI 总结（需 API Key）
    python 知识仓库.py --stats
    python 知识仓库.py --export 导出目录
    python 知识仓库.py --backup
    python 知识仓库.py --check-ai

Python 说明：
    命令行用任何 Python 3.9+；图形界面需要带 Tcl/Tk 的 Python（Windows 下用 pythonw.exe 启动）。
    TF-IDF 依赖 scikit-learn（本机已装）。
"""
from __future__ import annotations

import argparse
import calendar
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass

CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
DIARY_TAG = '日记'

APP_TITLE = '知识仓库'
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(HERE, '知识仓库.db')
SETTINGS_NAME = '设置.json'
SEED_CATEGORIES = ['技术', '工作', '学习', '生活', '健康', '兴趣', '其他']

STOP_GRAMS = {
    '什么', '怎么', '如何', '可以', '需要', '一个', '我的', '我们', '是不', '不是',
    '有没', '没有', '这个', '那个', '哪些', '请问', '一下', '就是', '还是', '以及',
    '因为', '所以', '但是', '如果', '然后', '关于', '对于', '进行', '通过', '他们',
}
STOP_EDGE = set('的了是在和与就都也很我你他它这那又还')


# ------------------------------------------------------------------ 基础
def now_text():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def normalize_space(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def content_hash(title, content):
    raw = (normalize_space(title) + '\n' + normalize_space(content)).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def derive_title(content, fallback='未命名'):
    for line in (content or '').splitlines():
        text = line.strip()
        if not text:
            continue
        text = re.sub(r'^#{1,6}\s*', '', text).strip()
        text = re.sub(r'^[-*+]\s+', '', text).strip()
        if text:
            return text[:80]
    return fallback


def human_time(ts):
    return ts or ''


def settings_path():
    return os.path.join(HERE, SETTINGS_NAME)


def load_settings():
    try:
        with open(settings_path(), encoding='utf-8-sig') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        with open(settings_path(), 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


# ------------------------------------------------------------------ 提醒
REMINDER_PREFIX = '提醒#'


def local_today():
    return datetime.date.today().strftime('%Y-%m-%d')


def parse_reminder(tags):
    for tag in tags or []:
        if tag.startswith(REMINDER_PREFIX):
            return tag[len(REMINDER_PREFIX):]
    return ''


def validate_date(text):
    text = (text or '').strip()
    if not text:
        return ''
    datetime.datetime.strptime(text, '%Y-%m-%d')
    return text


def validate_reminder(text):
    """提醒时间：YYYY-MM-DD 或 YYYY-MM-DD HH:MM（精确到分钟）。"""
    text = (text or '').strip().replace('T', ' ').replace('/', '-')
    if not text:
        return ''
    for fmt, out in (('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'),
                     ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M'),
                     ('%Y-%m-%d', '%Y-%m-%d')):
        try:
            return datetime.datetime.strptime(text, fmt).strftime(out)
        except ValueError:
            continue
    raise ValueError('时间格式应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM')


def due_reminders(store):
    now = datetime.datetime.now()
    today = now.strftime('%Y-%m-%d')
    now_stamp = now.strftime('%Y-%m-%d %H:%M')
    found = {}
    try:
        rows = list(store.conn.execute(
            'SELECT t.name AS tag, it.item_id AS item_id FROM tags t '
            'JOIN item_tags it ON it.tag_id=t.id WHERE t.name LIKE ?',
            (REMINDER_PREFIX + '%',)))
    except Exception:
        return []
    for row in rows:
        date = row['tag'][len(REMINDER_PREFIX):]
        if not date:
            continue
        if len(date) > 10:
            if date > now_stamp:
                continue
        elif date > today:
            continue
        item = store.item(row['item_id'])
        if item and not item['archived']:
            found[item['id']] = {'date': date, 'item': item}
    return sorted(found.values(), key=lambda entry: entry['date'])


def all_reminders(store):
    found = {}
    try:
        rows = list(store.conn.execute(
            'SELECT t.name AS tag, it.item_id AS item_id FROM tags t '
            'JOIN item_tags it ON it.tag_id=t.id WHERE t.name LIKE ?',
            (REMINDER_PREFIX + '%',)))
    except Exception:
        return []
    for row in rows:
        date = row['tag'][len(REMINDER_PREFIX):]
        if not date:
            continue
        item = store.item(row['item_id'])
        if item and not item['archived']:
            found[item['id']] = {'date': date, 'item': item}
    return sorted(found.values(),
                  key=lambda entry: (entry['date'], entry['item']['id']))


def set_item_reminder(store, item_id, date_text):
    tags = [tag for tag in store.item_tags(item_id)
            if not tag.startswith(REMINDER_PREFIX)]
    if date_text:
        tags.append(REMINDER_PREFIX + date_text)
    store.set_item_tags(item_id, tags)


def pretty_tags(text):
    result = []
    for tag in (text or '').split(','):
        tag = tag.strip()
        if not tag:
            continue
        if tag.startswith(REMINDER_PREFIX):
            result.append('⏰' + tag[len(REMINDER_PREFIX):][5:])
        else:
            result.append(tag)
    return ' · '.join(result)


STALE_TAG = '过时'
SUPERSEDED_PREFIX = '被替代#'


def superseded_by(tags):
    for tag in tags or []:
        if str(tag).startswith(SUPERSEDED_PREFIX):
            try:
                return int(str(tag)[len(SUPERSEDED_PREFIX):])
            except ValueError:
                return 0
    return 0


def is_stale(tags):
    tags = tags or []
    return (STALE_TAG in tags
            or any(str(t).startswith(SUPERSEDED_PREFIX) for t in tags))


def tags_of_row(row):
    try:
        text = row['tags_text']
    except (KeyError, IndexError):
        text = ''
    return [t.strip() for t in (text or '').split(',') if t.strip()]


def mark_item_stale(store, old_id, new_id=0):
    tags = [t for t in store.item_tags(old_id)
            if not str(t).startswith(SUPERSEDED_PREFIX)]
    if STALE_TAG not in tags:
        tags.append(STALE_TAG)
    if new_id:
        tags.append(SUPERSEDED_PREFIX + str(new_id))
    store.set_item_tags(old_id, tags)


# ------------------------------------------------------------------ 仓库
class Store:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._local = threading.local()
        last_error = None
        for _attempt in range(6):
            try:
                self.conn.execute('PRAGMA journal_mode=WAL')
                self.conn.execute('PRAGMA foreign_keys=ON')
                self._init_schema()
                return
            except sqlite3.OperationalError as exc:
                text = str(exc).lower()
                if 'locked' not in text and 'busy' not in text:
                    raise
                last_error = exc
                try:
                    self.conn.close()
                except Exception:
                    pass
                self._local = threading.local()
                time.sleep(0.6)
        raise last_error

    @property
    def conn(self):
        """每个线程一条连接：后台建索引 / 检索不会和 UI 线程抢同一条 sqlite 连接。"""
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA foreign_keys=ON')
            self._local.conn = conn
        return conn

    def _init_schema(self):
        self.conn.executescript('''
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            sort INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
            source TEXT NOT NULL DEFAULT '',
            hash TEXT NOT NULL DEFAULT '',
            starred INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_items_cat ON items(category_id);
        CREATE INDEX IF NOT EXISTS idx_items_hash ON items(hash);
        CREATE INDEX IF NOT EXISTS idx_items_arch ON items(archived);
        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS item_tags (
            item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            PRIMARY KEY (item_id, tag_id)
        );
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question TEXT NOT NULL,
            answer TEXT NOT NULL DEFAULT '',
            item_ids TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS embeddings (
            item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL,
            updated_at TEXT NOT NULL
        );
        ''')
        self.conn.commit()
        count = self.conn.execute('SELECT COUNT(1) FROM categories').fetchone()[0]
        if not count:
            for index, name in enumerate(SEED_CATEGORIES):
                self.conn.execute(
                    'INSERT OR IGNORE INTO categories(name, sort, created_at) VALUES(?,?,?)',
                    (name, index, now_text()))
            self.conn.commit()

    # ---- 分类
    def categories(self):
        return list(self.conn.execute(
            'SELECT c.*, (SELECT COUNT(1) FROM items i WHERE i.category_id=c.id '
            'AND i.archived=0) AS item_count FROM categories c ORDER BY c.sort, c.id'))

    def category_by_name(self, name):
        if not name:
            return None
        row = self.conn.execute('SELECT * FROM categories WHERE name=?', (name,)).fetchone()
        if row:
            return row
        cur = self.conn.execute(
            'INSERT INTO categories(name, sort, created_at) VALUES(?,?,?)',
            (name, 999, now_text()))
        self.conn.commit()
        return self.conn.execute('SELECT * FROM categories WHERE id=?',
                                 (cur.lastrowid,)).fetchone()

    def add_category(self, name):
        name = normalize_space(name)
        if not name:
            raise ValueError('分类名不能为空')
        self.conn.execute('INSERT OR IGNORE INTO categories(name, sort, created_at) '
                          'VALUES(?,?,?)', (name, 999, now_text()))
        self.conn.commit()
        return self.category_by_name(name)

    def rename_category(self, category_id, name):
        name = normalize_space(name)
        if not name:
            raise ValueError('分类名不能为空')
        self.conn.execute('UPDATE categories SET name=? WHERE id=?', (name, category_id))
        self.conn.commit()

    def delete_category(self, category_id):
        self.conn.execute('UPDATE items SET category_id=NULL WHERE category_id=?',
                          (category_id,))
        self.conn.execute('DELETE FROM categories WHERE id=?', (category_id,))
        self.conn.commit()

    # ---- 标签
    def tags_with_counts(self, limit=60):
        return list(self.conn.execute(
            'SELECT t.name, COUNT(1) AS item_count FROM tags t '
            'JOIN item_tags it ON it.tag_id=t.id '
            'JOIN items i ON i.id=it.item_id AND i.archived=0 '
            'GROUP BY t.id ORDER BY item_count DESC, t.name LIMIT ?', (limit,)))

    def item_tags(self, item_id):
        return [r[0] for r in self.conn.execute(
            'SELECT t.name FROM tags t JOIN item_tags it ON it.tag_id=t.id '
            'WHERE it.item_id=? ORDER BY t.name', (item_id,))]

    def set_item_tags(self, item_id, names):
        cleaned = []
        for name in names or []:
            name = normalize_space(name)
            if name and name not in cleaned:
                cleaned.append(name[:40])
        self.conn.execute('DELETE FROM item_tags WHERE item_id=?', (item_id,))
        for name in cleaned:
            self.conn.execute('INSERT OR IGNORE INTO tags(name) VALUES(?)', (name,))
            tag_id = self.conn.execute('SELECT id FROM tags WHERE name=?', (name,)).fetchone()[0]
            self.conn.execute('INSERT OR IGNORE INTO item_tags(item_id, tag_id) VALUES(?,?)',
                              (item_id, tag_id))
        self.conn.commit()
        return cleaned

    # ---- 条目
    def item(self, item_id):
        return self.conn.execute(
            'SELECT i.*, c.name AS category_name, '
            '(SELECT GROUP_CONCAT(t.name, \',\') FROM item_tags it JOIN tags t '
            ' ON t.id=it.tag_id WHERE it.item_id=i.id) AS tags_text '
            'FROM items i LEFT JOIN categories c ON c.id=i.category_id WHERE i.id=?',
            (item_id,)).fetchone()

    def list_items(self, category_id=None, inbox=False, starred=False, tag=None,
                   text=None, archived=False, limit=None):
        where = ['i.archived=?']
        params = [1 if archived else 0]
        if inbox:
            where.append('i.category_id IS NULL')
        elif category_id:
            where.append('i.category_id=?')
            params.append(int(category_id))
        if starred:
            where.append('i.starred=1')
        if tag:
            where.append('EXISTS (SELECT 1 FROM item_tags it JOIN tags t ON t.id=it.tag_id '
                         'WHERE it.item_id=i.id AND t.name=?)')
            params.append(tag)
        if text:
            like = '%' + text.strip() + '%'
            where.append('(i.title LIKE ? OR i.content LIKE ? OR EXISTS '
                         '(SELECT 1 FROM item_tags it JOIN tags t ON t.id=it.tag_id '
                         ' WHERE it.item_id=i.id AND t.name LIKE ?))')
            params += [like, like, like]
        sql = ('SELECT i.*, c.name AS category_name, '
               '(SELECT GROUP_CONCAT(t.name, \',\') FROM item_tags it JOIN tags t '
               ' ON t.id=it.tag_id WHERE it.item_id=i.id) AS tags_text, '
               '(SELECT GROUP_CONCAT(t.name, \' \') FROM item_tags it JOIN tags t '
               ' ON t.id=it.tag_id WHERE it.item_id=i.id) AS tags_search '
               'FROM items i LEFT JOIN categories c ON c.id=i.category_id '
               'WHERE ' + ' AND '.join(where) + ' ORDER BY i.updated_at DESC, i.id DESC')
        if limit:
            sql += ' LIMIT %d' % int(limit)
        return list(self.conn.execute(sql, params))

    def add_item(self, title, content, category_id=None, tags=None, source=''):
        title = normalize_space(title) or derive_title(content)
        content = (content or '').strip()
        if not title and not content:
            raise ValueError('标题和内容不能都为空')
        digest = content_hash(title, content)
        existing = self.conn.execute(
            'SELECT id FROM items WHERE hash=? AND archived=0', (digest,)).fetchone()
        if existing:
            return int(existing[0]), False
        stamp = now_text()
        cur = self.conn.execute(
            'INSERT INTO items(title, content, category_id, source, hash, created_at, updated_at) '
            'VALUES(?,?,?,?,?,?,?)',
            (title, content, int(category_id) if category_id else None, source or '',
             digest, stamp, stamp))
        item_id = int(cur.lastrowid)
        self.set_item_tags(item_id, tags or [])
        self.conn.commit()
        return item_id, True

    def save_item(self, item_id, title, content, category_id=None, tags=None,
                  source=None, starred=None):
        title = normalize_space(title) or derive_title(content)
        content = (content or '').strip()
        if not title and not content:
            raise ValueError('标题和内容不能都为空')
        digest = content_hash(title, content)
        stamp = now_text()
        if item_id is None:
            return self.add_item(title, content, category_id, tags, source or '')
        if source is None:
            row = self.conn.execute('SELECT source FROM items WHERE id=?', (item_id,)).fetchone()
            source = row['source'] if row else ''
        if starred is None:
            self.conn.execute(
                'UPDATE items SET title=?, content=?, category_id=?, source=?, hash=?, '
                'updated_at=? WHERE id=?',
                (title, content, int(category_id) if category_id else None,
                 source or '', digest, stamp, item_id))
        else:
            self.conn.execute(
                'UPDATE items SET title=?, content=?, category_id=?, source=?, hash=?, '
                'starred=?, updated_at=? WHERE id=?',
                (title, content, int(category_id) if category_id else None,
                 source or '', digest, 1 if starred else 0, stamp, item_id))
        self.set_item_tags(item_id, tags or [])
        self.conn.execute('DELETE FROM embeddings WHERE item_id=?', (item_id,))
        self.conn.commit()
        return item_id, True

    def set_starred(self, item_id, value):
        self.conn.execute('UPDATE items SET starred=?, updated_at=? WHERE id=?',
                          (1 if value else 0, now_text(), item_id))
        self.conn.commit()

    def archive_item(self, item_id, archived=True):
        self.conn.execute('UPDATE items SET archived=?, updated_at=? WHERE id=?',
                          (1 if archived else 0, now_text(), item_id))
        self.conn.commit()

    def delete_item(self, item_id):
        self.conn.execute('DELETE FROM item_tags WHERE item_id=?', (item_id,))
        self.conn.execute('DELETE FROM embeddings WHERE item_id=?', (item_id,))
        self.conn.execute('DELETE FROM items WHERE id=?', (item_id,))
        self.conn.commit()

    def stats(self):
        one = lambda sql: self.conn.execute(sql).fetchone()[0]
        return {
            'items': one('SELECT COUNT(1) FROM items WHERE archived=0'),
            'inbox': one('SELECT COUNT(1) FROM items WHERE archived=0 AND category_id IS NULL'),
            'categories': one('SELECT COUNT(1) FROM categories'),
            'tags': one('SELECT COUNT(1) FROM tags'),
            'questions': one('SELECT COUNT(1) FROM questions'),
        }

    # ---- 语义向量（bge-m3 等）
    def embedding_count(self, model):
        return self.conn.execute('SELECT COUNT(1) FROM embeddings WHERE model=?',
                                 (model,)).fetchone()[0]

    def missing_embedding_items(self, model, limit=None):
        sql = ('SELECT i.id, i.title, i.content, c.name AS category_name, '
               '(SELECT GROUP_CONCAT(t.name, \',\') FROM item_tags it JOIN tags t '
               ' ON t.id=it.tag_id WHERE it.item_id=i.id) AS tags_text '
               'FROM items i LEFT JOIN categories c ON c.id=i.category_id '
               'LEFT JOIN embeddings e ON e.item_id=i.id AND e.model=? '
               'WHERE i.archived=0 AND e.item_id IS NULL ORDER BY i.id')
        if limit:
            sql += ' LIMIT %d' % int(limit)
        return list(self.conn.execute(sql, (model,)))

    def set_embeddings(self, model, pairs):
        """pairs: [(item_id, dim, blob_float32), ...]"""
        stamp = now_text()
        for item_id, dim, blob in pairs:
            self.conn.execute(
                'INSERT OR REPLACE INTO embeddings(item_id, model, dim, vec, updated_at) '
                'VALUES(?,?,?,?,?)', (int(item_id), model, int(dim), blob, stamp))
        self.conn.commit()

    def load_embeddings(self, model):
        return list(self.conn.execute(
            'SELECT item_id, dim, vec FROM embeddings WHERE model=? ORDER BY item_id',
            (model,)))

    def clear_embeddings(self, model=None):
        if model:
            self.conn.execute('DELETE FROM embeddings WHERE model=?', (model,))
        else:
            self.conn.execute('DELETE FROM embeddings')
        self.conn.commit()

    # ---- 问句历史
    def save_question(self, question, answer, item_ids):
        self.conn.execute(
            'INSERT INTO questions(question, answer, item_ids, created_at) VALUES(?,?,?,?)',
            (question, answer or '', json.dumps(item_ids or [], ensure_ascii=False), now_text()))
        self.conn.commit()

    def recent_questions(self, limit=20):
        return list(self.conn.execute(
            'SELECT * FROM questions ORDER BY id DESC LIMIT ?', (limit,)))

    def search_questions(self, text='', limit=300):
        text = (text or '').strip()
        try:
            if text:
                like = '%' + text + '%'
                return list(self.conn.execute(
                    'SELECT * FROM questions WHERE question LIKE ? OR answer LIKE ? '
                    'ORDER BY id DESC LIMIT ?', (like, like, int(limit))))
            return list(self.conn.execute(
                'SELECT * FROM questions ORDER BY id DESC LIMIT ?', (int(limit),)))
        except Exception:
            return []

    # ---- 备份 / 导出
    def backup(self, folder=None):
        folder = folder or os.path.join(os.path.dirname(self.path), '备份')
        os.makedirs(folder, exist_ok=True)
        stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        dest = os.path.join(folder, '知识仓库_%s.db' % stamp)
        other = sqlite3.connect(dest)
        try:
            self.conn.backup(other)
        finally:
            other.close()
        return dest

    def export_markdown(self, folder):
        os.makedirs(folder, exist_ok=True)
        rows = list(self.conn.execute(
            'SELECT i.*, c.name AS category_name, '
            '(SELECT GROUP_CONCAT(t.name, \', \') FROM item_tags it JOIN tags t '
            ' ON t.id=it.tag_id WHERE it.item_id=i.id) AS tags_text '
            'FROM items i LEFT JOIN categories c ON c.id=i.category_id '
            'WHERE i.archived=0 ORDER BY c.name, i.id'))
        for row in rows:
            cat = row['category_name'] or '收件箱'
            safe_cat = re.sub(r'[\\/:*?"<>|]', '_', cat)
            out_dir = os.path.join(folder, safe_cat)
            os.makedirs(out_dir, exist_ok=True)
            safe_title = re.sub(r'[\\/:*?"<>|]', '_', row['title'] or '未命名')[:60]
            path = os.path.join(out_dir, '%05d_%s.md' % (row['id'], safe_title))
            front = ['---',
                     'title: %s' % json.dumps(row['title'], ensure_ascii=False),
                     'category: %s' % json.dumps(cat, ensure_ascii=False),
                     'tags: %s' % json.dumps(row['tags_text'] or '', ensure_ascii=False),
                     'created: %s' % row['created_at'],
                     'updated: %s' % row['updated_at'],
                     'source: %s' % json.dumps(row['source'] or '', ensure_ascii=False),
                     '---', '']
            with open(path, 'w', encoding='utf-8', newline='\n') as fh:
                fh.write('\n'.join(front))
                fh.write(row['content'] or '')
                fh.write('\n')
        return len(rows)

# ------------------------------------------------------------------ 检索
def query_grams(query):
    """问题 → 用于精确加分的词组（中文 2/3/4 字滑窗 + 英文单词）。"""
    q = (query or '').strip().lower()
    if not q:
        return []
    grams = set()
    for word in re.findall(r'[a-z0-9_]{2,}', q):
        grams.add(word)
    for run in re.findall(r'[\u4e00-\u9fff]+', q):
        length = len(run)
        if length <= 2:
            grams.add(run)
        for size in (2, 3, 4):
            for start in range(0, length - size + 1):
                gram = run[start:start + size]
                if gram in STOP_GRAMS:
                    continue
                if gram[0] in STOP_EDGE or gram[-1] in STOP_EDGE:
                    continue
                grams.add(gram)
        if 2 < length <= 10:
            grams.add(run)
    out = [g for g in grams if len(g) >= 2 or len(q) <= 2]
    out.sort(key=lambda g: (-len(g), g))
    return out[:48]


def exact_bonus(row, grams):
    title = (row['title'] or '').lower()
    body = ('%s\n%s\n%s\n%s' % (
        row['content'] or '', row['tags_text'] or '',
        row['category_name'] or '', row['title'] or '')).lower()
    total = sum(len(g) for g in grams) or 1
    hit = 0.0
    matched = []
    for gram in grams:
        if gram in title:
            hit += len(gram) * 1.7
            matched.append(gram)
        elif gram in body:
            hit += len(gram)
            matched.append(gram)
    return min(1.0, hit / total), matched


def make_snippet(content, grams, width=170):
    body = re.sub(r'\s+', ' ', content or '').strip()
    if not body:
        return ''
    lower = body.lower()
    best = None
    for gram in grams:
        index = lower.find(gram)
        if index >= 0 and (best is None or len(gram) > best[0]):
            best = (len(gram), index)
    if best:
        index = best[1]
        start = max(0, index - width // 2)
        end = min(len(body), index + width // 2)
        prefix = '…' if start > 0 else ''
        suffix = '…' if end < len(body) else ''
        return prefix + body[start:end] + suffix
    return body[:width] + ('…' if len(body) > width else '')


class SearchIndex:
    """字符 n-gram TF-IDF。中文不需要分词，几千条以内很快；有变更时惰性重建。"""

    def __init__(self, store):
        self.store = store
        self.dirty = True
        self.vectorizer = None
        self.matrix = None
        self.rows = []
        self._lock = threading.RLock()

    def mark_dirty(self):
        self.dirty = True

    def ensure(self):
        with self._lock:
            if self.dirty or self.matrix is None:
                self._build()

    def build_async(self):
        """后台预建索引：让第一次「提问」不用干等 sklearn 导入。"""
        threading.Thread(target=self._safe_build, daemon=True).start()

    def _safe_build(self):
        try:
            self.ensure()
        except Exception:
            pass

    def _build(self):
        import numpy as np
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
        except ImportError as exc:
            raise RuntimeError('缺少 scikit-learn：请先 pip install scikit-learn（图形界面请用带它的 Python）。') from exc

        self.rows = self.store.list_items(archived=False)
        self.dirty = False
        if not self.rows:
            self.vectorizer = None
            self.matrix = None
            return
        texts = []
        for row in self.rows:
            title = row['title'] or ''
            tags = row['tags_text'] or ''
            category = row['category_name'] or ''
            texts.append('%s %s\n%s\n%s\n%s' % (title, title, row['content'] or '', tags, category))
        self.vectorizer = TfidfVectorizer(
            analyzer='char', ngram_range=(1, 3), min_df=1, max_features=200000,
            sublinear_tf=True, dtype=np.float32)
        self.matrix = self.vectorizer.fit_transform(texts)

    def search(self, query, top_k=8, category_id=None, tag=None, starred=False):
        with self._lock:
            return self._search(query, top_k, category_id, tag, starred)

    def _search(self, query, top_k=8, category_id=None, tag=None, starred=False):
        query = (query or '').strip()
        if not query:
            return []
        self.ensure()
        if not self.rows or self.vectorizer is None:
            return []
        qv = self.vectorizer.transform([query])
        sims = (self.matrix @ qv.T).toarray().ravel()
        grams = query_grams(query)
        results = []
        for index, row in enumerate(self.rows):
            if category_id and int(row['category_id'] or 0) != int(category_id):
                continue
            if starred and not row['starred']:
                continue
            if tag and tag.lower() not in (row['tags_text'] or '').lower():
                continue
            cosine = float(sims[index])
            bonus, matched = exact_bonus(row, grams)
            if bonus == 0 and cosine < 0.08:
                continue
            # 短条目在 TF-IDF 里天然占便宜（维度少），加一点长度先验压一压。
            clean_len = len(re.sub(r'\s+', '', row['content'] or ''))
            length_prior = 0.6 + 0.4 * min(1.0, clean_len / 240.0)
            score = (0.72 * cosine + 0.28 * bonus) * length_prior
            if score <= 0.0005:
                continue
            results.append({
                'id': row['id'],
                'title': row['title'],
                'content': row['content'],
                'category_id': row['category_id'],
                'category_name': row['category_name'],
                'tags_text': row['tags_text'],
                'source': row['source'],
                'updated_at': row['updated_at'],
                'created_at': (row['created_at'] if 'created_at' in row.keys()
                               else row['updated_at']),
                'starred': row['starred'],
                'score': score,
                'cosine': cosine,
                'bonus': bonus,
                'matched': matched[:8],
                'snippet': make_snippet(row['content'], matched or grams),
            })
        results.sort(key=lambda r: r['score'], reverse=True)
        if results:
            cutoff = max(0.008, results[0]['score'] * 0.15)
            results = [r for r in results if r['score'] >= cutoff]
        return results[:max(1, int(top_k))]


# ------------------------------------------------------------------ AI（可选）
SYSTEM_PROMPT = (
    '你是用户的个人知识库助手。优先参考已有资料，允许联网搜索以及自主回答：'
    '资料不足或没有相关资料时，不必局限于资料，可以结合你自己的知识自主回答'
    '（当前模型或接口支持联网时也可以联网搜索核实）。'
    '引用资料时用【1】【2】标在句末；属于你自己知识或联网得到的内容，请明确标注'
    '“（自主回答）”或“（联网搜索）”，不要伪装成资料里的内容。'
    '标了「⚠已过时」的资料只作历史参考，不要采用其中被后续记录更新的信息。'
    '回答用中文，用简洁自然的聊天语气：先给结论，再用要点展开。'
    '不要在回答末尾自行罗列参考资料或链接清单（程序会在最后单独列出引用依据）。'
    '你不能自己设置闹钟或定时提醒；若用户要求提醒而系统没有说明已创建，请让用户用「＋随手记」里的待办（设置提醒）来建。'
)


def ai_config(settings=None):
    cfg = settings if settings is not None else load_settings()
    key = (str(cfg.get('api_key') or '').strip()
           or os.environ.get('KB_AI_KEY') or os.environ.get('DEEPSEEK_API_KEY')
           or os.environ.get('OPENAI_API_KEY'))
    if not key:
        return None
    base = str(cfg.get('api_base') or '').strip() or os.environ.get('KB_AI_BASE')
    if not base:
        if os.environ.get('DEEPSEEK_API_KEY'):
            base = 'https://api.deepseek.com'
        else:
            base = 'https://api.openai.com/v1'
    model = str(cfg.get('api_model') or '').strip() or os.environ.get('KB_AI_MODEL')
    if not model:
        model = 'deepseek-chat' if 'deepseek' in base.lower() else 'gpt-4o-mini'
    return {
        'key': key,
        'base': base.rstrip('/'),
        'model': model,
    }


# ------------------------------------------------------------------ 模型分配
# 每个会调用模型的功能都可以单独选：本地 Ollama 模型 / 云端 API 模型 / Whisper 尺寸。
# 存在 设置.json 的 model_assign 里，值格式：local|模型名、api|模型名、whisper|尺寸。
MODEL_TASKS = (
    ('understand', '问题预审（情景/提醒词）', 'text'),
    ('rerank', '检索重排（筛不相关+排序）', 'text'),
    ('classify', 'AI 归类 / 打标签', 'text'),
    ('conflict', '查矛盾 / 过时判断', 'text'),
    ('book', '书籍蒸馏', 'text'),
    ('video_points', '视频知识点提取', 'text'),
    ('subtitle', '双语字幕翻译', 'text'),
    ('vision', '视频画面分析', 'vision'),
    ('image_note', '随手记图片识别', 'vision'),
    ('whisper', '视频语音转写', 'whisper'),
    ('embed', '语义向量（检索索引）', 'embed'),
)
MODEL_TASK_NAMES = {key: label for key, label, _kind in MODEL_TASKS}
MODEL_TASK_KINDS = {key: kind for key, _label, kind in MODEL_TASKS}
WHISPER_SIZES = ('tiny', 'base', 'small', 'medium', 'large-v3', 'large-v3-turbo')
EMBED_NAME_HINTS = ('bge', 'embed', 'nomic')


def task_model(settings, task):
    """读某个功能的模型分配：返回 (kind, model)，没分配返回 ('', '')。
    kind 是 'local'（Ollama 模型）/ 'api'（云端 API 模型）/ 'whisper'（语音尺寸）。"""
    settings = settings if isinstance(settings, dict) else {}
    assign = settings.get('model_assign')
    if not isinstance(assign, dict):
        return '', ''
    raw = str(assign.get(task) or '').strip()
    if '|' not in raw:
        return '', ''
    kind, model = raw.split('|', 1)
    kind, model = kind.strip().lower(), model.strip()
    if kind not in ('local', 'api', 'whisper') or not model:
        return '', ''
    return kind, model


def assignment_label(raw):
    raw = str(raw or '').strip()
    if not raw or '|' not in raw:
        return '跟随默认'
    kind, model = raw.split('|', 1)
    kind = kind.strip().lower()
    if kind in ('local', 'whisper'):
        return '本地 · ' + model.strip()
    if kind == 'api':
        return '云端 API · ' + model.strip()
    return '跟随默认'


def api_config_with_model(config, model):
    """复制一份 API 配置并换掉模型名。"""
    if not config:
        return None
    out = dict(config)
    if str(model or '').strip():
        out['model'] = str(model).strip()
    return out


def installed_ollama_models(app):
    """当前 Ollama 里装了的模型名（拿不到就返回空列表）。"""
    try:
        cache = getattr(app.ollama, '_models_cache', None)
        if cache:
            return list(cache)
        return list(app.ollama.models(timeout=2))
    except Exception:
        return []


def task_choice_options(settings, task, names=None):
    """模型分配下拉框的选项：返回 [(显示文字, 存储值)]。"""
    settings = settings if isinstance(settings, dict) else {}
    names = list(names or [])
    kind = MODEL_TASK_KINDS.get(task, 'text')
    api = ai_config(settings)
    options = []
    if kind == 'whisper':
        current = str(settings.get('whisper_model') or 'small')
        options.append(('跟随默认（当前 %s）' % current, ''))
        for size in WHISPER_SIZES:
            options.append(('本地 · %s' % size, 'whisper|' + size))
        return options
    if kind == 'embed':
        current = str(settings.get('embed_model') or 'bge-m3:latest')
        options.append(('跟随默认（当前 %s）' % current, ''))
        candidates = [n for n in names
                      if any(k in n.lower() for k in EMBED_NAME_HINTS)]
        if current and current not in candidates:
            candidates.insert(0, current)
        if not candidates:
            candidates = ['bge-m3:latest']
        for name in candidates:
            options.append(('本地 · %s' % name, 'local|' + name))
        return options
    local = [n for n in names
             if not any(k in n.lower() for k in EMBED_NAME_HINTS)]
    if kind == 'vision':
        current = str(settings.get('vision_model') or 'qwen3-vl:8b-instruct')
        options.append(('跟随默认（当前 %s）' % current, ''))
        for name in local:
            options.append(('本地 · %s' % name, 'local|' + name))
        api_vis = str(settings.get('api_vision_model') or '').strip()
        if api and (api_vis or api.get('model')):
            label = api_vis or api.get('model')
            options.append(('云端 API · %s' % label, 'api|' + label))
        return options
    # 文本类任务
    options.append(('跟随默认（跟随问答模型）', ''))
    for name in local:
        options.append(('本地 · %s' % name, 'local|' + name))
    if api:
        options.append(('云端 API · %s' % api['model'], 'api|' + api['model']))
    return options


def ai_check(config=None):
    import requests
    config = config or ai_config()
    if not config:
        return False, '没有找到 API Key（DEEPSEEK_API_KEY / OPENAI_API_KEY / KB_AI_KEY）。'
    try:
        resp = requests.get(config['base'] + '/models',
                            headers={'Authorization': 'Bearer ' + config['key']},
                            timeout=15)
    except Exception as exc:
        return False, '连不上 %s：%s' % (config['base'], exc)
    if resp.status_code == 200:
        return True, 'OK（%s · %s）' % (config['base'], config['model'])
    detail = (resp.text or '').strip()[:300]
    return False, 'HTTP %s：%s' % (resp.status_code, detail)


# ------------------------------------------------------------------ 联网搜索
SEARCH_PROVIDER_CHOICES = (
    ('free', '内置免费搜索（360 / 百度，无需 Key）'),
    ('tavily', 'Tavily（需 Key）'),
    ('bocha', '博查（需 Key）'),
    ('off', '关闭联网搜索'),
)
# 内置的 OpenAI 兼容接口预设：别人没有 Ollama 也能选一个云端接口、填自己的 Key 就用
API_PROVIDER_PRESETS = (
    ('deepseek', 'DeepSeek', 'https://api.deepseek.com', 'deepseek-chat'),
    ('openai', 'OpenAI', 'https://api.openai.com/v1', 'gpt-4o-mini'),
    ('siliconflow', '硅基流动 SiliconFlow', 'https://api.siliconflow.cn/v1',
     'Qwen/Qwen2.5-7B-Instruct'),
    ('dashscope', '阿里云百炼（通义千问）',
     'https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-plus'),
    ('moonshot', 'Kimi（月之暗面）', 'https://api.moonshot.cn/v1', 'moonshot-v1-8k'),
    ('zhipu', '智谱 GLM', 'https://open.bigmodel.cn/api/paas/v4', 'glm-4-flash'),
    ('openrouter', 'OpenRouter', 'https://openrouter.ai/api/v1', 'deepseek/deepseek-chat'),
    ('custom', '自定义（自己填地址和模型名）', '', ''),
)
_SEARCH_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/124.0 Safari/537.36')


def search_settings(settings=None):
    """读取联网搜索配置：返回 (provider, key)。provider: bing / tavily / bocha / off。"""
    settings = settings if isinstance(settings, dict) else load_settings()
    provider = str(settings.get('search_provider') or 'free').strip().lower()
    key = str(settings.get('search_api_key') or '').strip()
    if provider == 'bing':  # 旧版本的默认值：必应 RSS 对长中文问句不可靠，改为内置免费搜索
        provider = 'free'
    if provider not in ('free', 'tavily', 'bocha', 'off'):
        provider = 'free'
    if provider in ('tavily', 'bocha') and not key:
        provider = 'free'
    return provider, key


def _html_clean(text):
    import html as _html
    text = re.sub(r'<[^>]+>', ' ', str(text or ''))
    return re.sub(r'\s+', ' ', _html.unescape(text)).strip()


def _page_text(text):
    return re.sub(r'\s+', ' ', str(text or '')).strip()


def _node_text(node):
    """取节点里的可见文字（跳过 script/style/noscript）。"""
    parts = []
    for el in node.iter():
        tag = el.tag
        if not isinstance(tag, str) or tag.lower() in ('script', 'style', 'noscript'):
            continue
        if el.text:
            parts.append(el.text)
        if el.tail:
            parts.append(el.tail)
    text = _page_text(' '.join(parts))
    # 高亮词被标签拆开后会在汉字之间留下空格，这里去掉
    text = re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])', '', text)
    text = re.sub(r'\s+([，。：；！？、）】》])', r'\1', text)
    text = re.sub(r'([（【《])\s+', r'\1', text)
    return text


def _so360_search(query, limit=4, timeout=12):
    """360 搜索网页版（免费、无需 Key）。返回 [{'title','url','snippet'}]。"""
    import requests
    import lxml.html
    resp = requests.get('https://www.so.com/s', params={'q': query},
                        headers={'User-Agent': _SEARCH_UA,
                                 'Accept-Language': 'zh-CN,zh;q=0.9'},
                        timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('360 搜索 HTTP %s' % resp.status_code)
    html_text = resp.content.decode('utf-8', errors='replace')
    doc = lxml.html.fromstring(html_text)
    out = []
    seen = set()
    for li in doc.xpath("//li[contains(@class,'res-list')]"):
        a = li.xpath(".//h3[contains(@class,'res-title')]//a[@href]")
        if not a:
            continue
        href = str(a[0].get('href') or '').strip()
        title_raw = _html_clean(a[0].text_content())
        title = title_raw[:120]
        if not title or not href or href in seen:
            continue
        if any(bad in title for bad in ('其他人还搜了', '大家还在搜', '相关搜索')):
            continue
        full = _node_text(li)
        snip = full[len(title_raw):].strip() if full.startswith(title_raw) else full
        if '广告' in snip[-12:]:
            continue
        snip = re.sub(r'反馈\s*$', '', snip).strip()
        snip = re.sub(r'[A-Za-z0-9.-]+\.[A-Za-z]{2,}\s*$', '', snip).strip()
        seen.add(href)
        out.append({'title': title, 'url': href, 'snippet': snip[:400]})
        if len(out) >= limit:
            break
    return out


def _baidu_search(query, limit=4, timeout=12):
    """百度网页版（免费、无需 Key）。返回 [{'title','url','snippet'}]。"""
    import requests
    import lxml.html
    resp = requests.get('https://www.baidu.com/s',
                        params={'wd': query, 'rn': max(int(limit) + 5, 10)},
                        headers={'User-Agent': _SEARCH_UA,
                                 'Accept-Language': 'zh-CN,zh;q=0.9'},
                        timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('百度搜索 HTTP %s' % resp.status_code)
    html_text = resp.content.decode('utf-8', errors='replace')
    doc = lxml.html.fromstring(html_text)
    out = []
    seen = set()
    for card in doc.xpath("//div[contains(@class,'c-container') and contains(@class,'result')]"):
        a = card.xpath(".//h3//a[@href]")
        if not a:
            continue
        href = str(a[0].get('href') or '').strip()
        title_raw = _html_clean(a[0].text_content())
        title = title_raw[:120]
        if not title or not href or href in seen or len(title) < 2:
            continue
        if 'baidu.php' in href:  # 推广广告
            continue
        full = _node_text(card)
        snip = full[len(title_raw):].strip() if full.startswith(title_raw) else full.replace(title_raw, '', 1).strip()
        snip = re.sub(r'(百度教育|百度百科|百度知道|百度学术)\s*$', '', snip).strip()
        seen.add(href)
        out.append({'title': title, 'url': href, 'snippet': snip[:400]})
        if len(out) >= limit:
            break
    return out


def _free_search(query, limit=4, timeout=10):
    """内置免费搜索：先 360，不够再用百度补，都失败才退回必应 RSS。"""
    results = []
    seen_titles = set()
    errors = []
    for fn in (_so360_search, _baidu_search):
        try:
            part = fn(query, limit=limit + 2, timeout=timeout)
        except Exception as exc:
            errors.append(str(exc)[:80])
            continue
        for item in part:
            key = re.sub(r'\s+', '', str(item.get('title') or '')).lower()
            if not key or key in seen_titles:
                continue
            seen_titles.add(key)
            results.append(item)
            if len(results) >= limit:
                return results
    if not results:
        try:
            return _bing_search(query, limit=limit, timeout=timeout)
        except Exception as exc:
            errors.append(str(exc)[:80])
    if not results and errors:
        raise RuntimeError('；'.join(errors))
    return results


def _bing_search(query, limit=4, timeout=12):
    import requests
    import urllib.parse
    import xml.etree.ElementTree as ET
    url = 'https://www.bing.com/search?format=rss&count=%d&q=%s' % (
        max(int(limit), 5), urllib.parse.quote(query))
    resp = requests.get(url, headers={'User-Agent': _SEARCH_UA}, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('必应搜索 HTTP %s' % resp.status_code)
    try:
        root = ET.fromstring(resp.content)
    except Exception as exc:
        raise RuntimeError('必应搜索返回格式无法解析：%s' % exc)
    out = []
    seen = set()
    for item in root.iter('item'):
        title = _html_clean(item.findtext('title') or '')[:120]
        link = (item.findtext('link') or '').strip()
        desc = _html_clean(item.findtext('description') or '')[:400]
        if not title or not link or link in seen:
            continue
        seen.add(link)
        out.append({'title': title, 'url': link, 'snippet': desc})
        if len(out) >= limit:
            break
    return out


def _tavily_search(query, key, limit=4, timeout=15):
    import requests
    resp = requests.post('https://api.tavily.com/search',
                         json={'api_key': key, 'query': query,
                               'max_results': int(limit), 'search_depth': 'basic'},
                         timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('Tavily HTTP %s：%s' % (resp.status_code, (resp.text or '')[:120]))
    data = resp.json()
    out = []
    for item in (data.get('results') or [])[:limit]:
        title = _html_clean(item.get('title') or '')[:120]
        url = str(item.get('url') or '').strip()
        snippet = _html_clean(item.get('content') or '')[:400]
        if title and url:
            out.append({'title': title, 'url': url, 'snippet': snippet})
    return out


def _bocha_search(query, key, limit=4, timeout=15):
    import requests
    resp = requests.post('https://api.bochaai.com/v1/web-search',
                         headers={'Authorization': 'Bearer ' + key,
                                  'Content-Type': 'application/json'},
                         json={'query': query, 'summary': True, 'count': int(limit)},
                         timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('博查 HTTP %s：%s' % (resp.status_code, (resp.text or '')[:120]))
    data = resp.json()
    pages = (((data.get('data') or {}).get('webPages') or {}).get('value')
             or data.get('webPages') or [])
    out = []
    for item in list(pages)[:limit]:
        title = _html_clean(item.get('name') or item.get('title') or '')[:120]
        url = str(item.get('url') or '').strip()
        snippet = _html_clean(item.get('summary') or item.get('snippet') or '')[:400]
        if title and url:
            out.append({'title': title, 'url': url, 'snippet': snippet})
    return out


def web_search(query, limit=4, settings=None, timeout=12):
    """联网搜索：返回 [{'title','url','snippet'}]。
    默认必应 RSS（免费、无需 Key）；也可在「API 设置」里选 Tavily / 博查 / 关闭。"""
    query = normalize_space(query or '')[:200]
    if not query:
        return []
    provider, key = search_settings(settings)
    if provider == 'off':
        return []
    if provider == 'tavily':
        return _tavily_search(query, key, limit=limit, timeout=timeout)
    if provider == 'bocha':
        return _bocha_search(query, key, limit=limit, timeout=timeout)
    return _free_search(query, limit=limit, timeout=min(timeout, 10))


def make_web_items(hits, limit=4):
    """把搜索结果转成和本地条目同结构的「网络资料」伪条目，供上下文和引用依据使用。"""
    stamp = now_text()
    items = []
    for index, hit in enumerate(list(hits or [])[:limit], 1):
        title = str(hit.get('title') or '').strip()[:140] or ('网页结果 %d' % index)
        url = str(hit.get('url') or '').strip()
        snippet = str(hit.get('snippet') or '').strip()[:400]
        if not url:
            continue
        items.append({
            'id': 'web:%d' % index,
            'title': title,
            'content': snippet,
            'category_name': '网络搜索',
            'tags_text': '联网搜索',
            'source': url,
            'updated_at': stamp,
            'created_at': stamp,
            'via': '联网搜索',
            'is_web': True,
            'score': 0.0, 'cosine': 0.0, 'bonus': 0.0,
            'matched': [], 'snippet': snippet,
        })
    return items


def filter_search_rows(rows, flt):
    """按「类型 / 分类 / 导入时间 / 标签 / 来源」过滤检索结果。flt 缺省或值为全部时不过滤。"""
    flt = flt or {}
    kind = flt.get('type') or '全部'
    cat = flt.get('category') or '全部'
    start = flt.get('start') or ''
    end = flt.get('end') or ''
    tag = (flt.get('tag') or '').strip().lower()
    source_q = (flt.get('source') or '').strip().lower()
    source_terms = [w for w in re.split(r'\s+', source_q) if w]
    exclude = [w.lower() for w in (flt.get('exclude') or []) if w]
    title_q = (flt.get('title') or '').strip().lower()
    out = []
    for row in rows:
        tags = [t.strip() for t in (row.get('tags_text') or '').split(',') if t.strip()]
        if title_q and title_q not in (row.get('title') or '').lower():
            continue
        if exclude:
            blob = ((row.get('title') or '') + ' '
                    + (row.get('content') or '') + ' '
                    + (row.get('tags_text') or '') + ' '
                    + (row.get('category_name') or '')).lower()
            if any(word in blob for word in exclude):
                continue
        if kind != '全部':
            if kind == '日记' and DIARY_TAG not in tags:
                continue
            if kind == '待办' and not any(t.startswith(REMINDER_PREFIX) for t in tags):
                continue
            if kind == '视频' and '视频' not in tags:
                continue
            if kind == '图片' and '图片' not in tags:
                continue
            if kind == '书籍' and '书籍' not in tags:
                continue
            if kind in ('事实', '方法', '偏好', '决定', '教训', '故事', '观点'):
                if item_memory_type(tags) != kind:
                    continue
        if cat != '全部' and (row.get('category_name') or '收件箱') != cat:
            continue
        day = (row.get('created_at') or row.get('updated_at') or '')[:10]
        if start and day and day < start:
            continue
        if end and day and day > end:
            continue
        if tag and tag not in (row.get('tags_text') or '').lower():
            continue
        if source_terms:
            src = ' '.join(str(row.get(k) or '') for k in (
                'source', 'prov_label', 'prov_code', 'prov_ref', 'prov_time')).lower()
            if any(term not in src for term in source_terms):
                continue
        out.append(row)
    return out


def pretty_source(source, width=34):
    """列表里显示的短来源：Downloads 之类目录下的文件只留文件名，其余路径留「上级目录\文件名」，过长的截断。"""
    text = re.sub(r'\s+', ' ', str(source or '')).strip()
    if not text:
        return ''
    if not (text.lower().startswith('http') or text.startswith('书:')):
        norm = text.replace('/', '\\')
        parts = [p for p in norm.split('\\') if p]
        if len(parts) >= 2:
            name, parent = parts[-1], parts[-2]
            if parent.lower() in ('downloads', 'desktop', 'documents', '桌面', '下载', '文档'):
                text = name
            else:
                text = parent + '\\' + name
    if len(text) > width:
        text = text[:width - 1] + '…'
    return text


def source_filter_hints(store, limit=30):
    """给「来源」条件下的下拉框挑常用筛选词：从现有条目的来源里统计常见标记 / 目录名。"""
    try:
        rows = store.conn.execute(
            "SELECT source, COUNT(*) AS n FROM items WHERE archived=0 AND source != '' "
            "GROUP BY source ORDER BY n DESC").fetchall()
    except Exception:
        return []
    tokens = ['抖音', 'douyin', '随手记', '手写', '手机随手记', '命令行', '书:',
              '[KB]', '.mp4', '.md', '.txt', '.pdf', '视频']
    counts = {t: 0 for t in tokens}
    dir_counts = {}
    generic = {'c:', 'd:', 'users', 'downloads', 'desktop', 'documents',
               '桌面', '文档'}
    for row in rows:
        src = str(row[0] or '')
        n = int(row[1] or 0)
        low = src.lower()
        for token in tokens:
            if token.lower() in low:
                counts[token] += n
        norm = src.replace('/', '\\')
        if '\\' in norm and not low.startswith('http'):
            parts = [p for p in norm.split('\\') if p]
            for part in parts[:-1]:
                if part.lower() in generic or len(part) < 2 or len(part) > 24:
                    continue
                dir_counts[part] = dir_counts.get(part, 0) + n
    for name, n in dir_counts.items():
        if n >= 3:
            counts[name] = max(counts.get(name, 0), n)
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [token for token, n in ordered if n > 0][:limit]


PROVENANCE_PATH = os.path.join(HERE, '来源编号.json')
PROVENANCE_KINDS = ('视频', '书籍', '文件', '随手记')
VIDEO_SOURCE_EXTS = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv',
                     '.m4v', '.wmv', '.mpg', '.mpeg')
_PROVENANCE_LOCK = threading.RLock()


def _load_provenance():
    try:
        with open(PROVENANCE_PATH, encoding='utf-8') as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get('groups'), dict):
            if not isinstance(data.get('next'), dict):
                data['next'] = {}
            return data
    except Exception:
        pass
    return {'next': {}, 'groups': {}}


def _save_provenance(data):
    try:
        with open(PROVENANCE_PATH, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _norm_base_name(path):
    return os.path.basename(str(path or '').replace('/', '\\')).strip().lower()


def _video_url_map():
    """文件名（小写）→ 视频链接：来自 已同步收藏.json / 已分析链接.json / 已下载.json。"""
    mapping = {}
    here = HERE
    try:
        with open(os.path.join(here, '已同步收藏.json'), encoding='utf-8') as fh:
            sync = json.load(fh)
        if isinstance(sync, dict):
            for video_id, path in sync.items():
                if isinstance(path, str) and path:
                    base = _norm_base_name(path)
                    if base and base not in mapping:
                        mapping[base] = 'https://www.douyin.com/video/%s' % video_id
    except Exception:
        pass
    try:
        with open(os.path.join(here, '已分析链接.json'), encoding='utf-8') as fh:
            links = json.load(fh)
        if isinstance(links, dict):
            for key, info in links.items():
                if isinstance(info, dict) and info.get('url'):
                    base = _norm_base_name(info.get('file') or key)
                    if base:
                        mapping[base] = str(info['url']).strip()
    except Exception:
        pass
    try:
        with open(os.path.join(here, '已下载.json'), encoding='utf-8') as fh:
            downloaded = json.load(fh)
        if isinstance(downloaded, dict):
            for url, info in downloaded.items():
                if isinstance(info, dict) and info.get('path'):
                    base = _norm_base_name(info.get('path'))
                    if base and base not in mapping:
                        mapping[base] = str(url).strip()
    except Exception:
        pass
    return mapping


def _provenance_kind_key_ref(row, url_map):
    """判定一条信息的导入方式（视频/书籍/文件/随手记）→ (kind, 分组键, 引用：链接/书名/地址)。"""
    source = str(row.get('source') or '').strip()
    tags = set(t.strip() for t in str(row.get('tags_text') or '').split(',') if t.strip())
    low = source.lower()
    if source.startswith('书:') or '书籍' in tags:
        name = ''
        if source.startswith('书:'):
            name = source[2:].split('#', 1)[0].strip()
        if not name:
            name = str(row.get('title') or '').strip()[:60]
        if not name:
            name = '未命名书籍'
        return '书籍', 'book:' + name, name
    if low.startswith('http://') or low.startswith('https://'):
        return '视频', 'video:' + source, source
    base = _norm_base_name(source) if source else ''
    url = url_map.get(base, '') if base else ''
    if url:
        return '视频', 'video_file:' + base, url
    if '视频' in tags or low.endswith(VIDEO_SOURCE_EXTS):
        key = ('video_file:' + base) if base else ('video_item:%s' % row.get('id'))
        return '视频', key, source
    if ('\\' in source or '/' in source) and source:
        norm = source.replace('/', '\\').lower()
        return '文件', 'file:' + norm, source
    return '随手记', 'note:%s' % row.get('id'), (source or '手写')


def attach_provenance(store, items):
    """给每条信息挂上「来源标签」：编号（按导入方式分别 1,2,3…）、链接/书名/本地地址、导入时间。
    按导入时间先后给新来源分配编号，结果记在 来源编号.json（已编号的保持不变）。"""
    dict_items = [it for it in items if isinstance(it, dict)]
    if not dict_items:
        return items
    with _PROVENANCE_LOCK:
        data = _load_provenance()
        groups = data['groups']
        nxt = data['next']
        url_map = _video_url_map()
        changed = False
        try:
            all_rows = [dict(r) for r in store.list_items(archived=False)]
        except Exception:
            all_rows = list(dict_items)
        all_rows.sort(key=lambda r: ((r.get('created_at') or r.get('updated_at') or ''),
                                     r.get('id') or 0))
        for row in all_rows:
            try:
                kind, key, ref = _provenance_kind_key_ref(row, url_map)
            except Exception:
                continue
            entry = groups.get(key)
            if entry is None:
                num = int(nxt.get(kind) or 0) + 1
                nxt[kind] = num
                entry = {
                    'kind': kind,
                    'number': num,
                    'ref': ref,
                    'time': (row.get('created_at') or row.get('updated_at') or '')[:16],
                }
                groups[key] = entry
                changed = True
            elif entry.get('kind') == '视频' and ref.lower().startswith('http'):
                old_ref = str(entry.get('ref') or '')
                if not old_ref.lower().startswith('http') and old_ref != ref:
                    entry['ref'] = ref
                    changed = True
        for it in dict_items:
            try:
                kind, key, ref = _provenance_kind_key_ref(it, url_map)
            except Exception:
                continue
            entry = groups.get(key)
            if not entry:
                continue
            code = '%s#%d' % (entry.get('kind') or kind, int(entry.get('number') or 0))
            prov_ref = str(entry.get('ref') or ref or it.get('source') or '')
            it['prov_group'] = key
            it['prov_code'] = code
            it['prov_ref'] = prov_ref
            it['prov_time'] = str(entry.get('time') or '')
            it['prov_label'] = ' '.join(p for p in (code, prov_ref, it['prov_time']) if p)
        if changed:
            _save_provenance(data)
    return items


def provenance_display(item, ref_width=46):
    """列表「来源标签」列显示的短文本：编号 · 链接/书名/地址 · 导入时间。"""
    code = str(item.get('prov_code') or '').strip()
    if not code:
        return pretty_source(item.get('source'))
    ref = str(item.get('prov_ref') or '').strip()
    if ref and not ref.lower().startswith('http'):
        ref = pretty_source(ref, ref_width)
    elif len(ref) > ref_width + 20:
        ref = ref[:ref_width + 19] + '…'
    return ' · '.join(p for p in (code, ref, str(item.get('prov_time') or '').strip()) if p)


def provenance_preview(item):
    """预览里显示的完整来源标签说明，按「编号 → 链接/书名/地址 → 导入时间」顺序。"""
    code = str(item.get('prov_code') or '').strip()
    if not code:
        return ''
    kind = code.split('#', 1)[0]
    ref = str(item.get('prov_ref') or item.get('source') or '').strip()
    label = {'视频': '视频链接', '书籍': '书名', '文件': '本地地址'}.get(kind, '来源')
    if kind == '视频' and ref and not ref.lower().startswith('http'):
        label = '本地地址（该视频未记录链接）'
    lines = ['来源标签：' + code]
    if ref:
        lines.append('%s：%s' % (label, ref))
    if item.get('prov_time'):
        lines.append('导入时间：' + str(item.get('prov_time')))
    return '\n'.join(lines)


WIKILINK_RE = re.compile(r'\[\[([^\[\]\n]+?)\]\]')


def parse_search_query(raw):
    """解析搜索框运算符：tag: 标签  type: 类型  category: 分类  after:/before: 日期
    time: 近7天…  title: 标题词  source: 来源词  -排除词  "短语"。其余词作为关键词。"""
    out = {'text': '', 'exclude': [], 'title': '', 'tag': '', 'type': '',
           'category': '', 'after': '', 'before': '', 'time_preset': '',
           'source': ''}
    parts = []
    tokens = re.findall(r'(?:[^\s"]+|"[^"]*")+', raw or '')
    for token in tokens:
        clean = token.strip('"')
        if token.startswith('-') and len(token) > 1 and not token.startswith('--'):
            out['exclude'].append(token[1:].strip('"'))
            continue
        m = re.match(r'^(tag|标签):(.+)$', token, re.I)
        if m:
            out['tag'] = m.group(2).strip('"').lstrip('#'); continue
        m = re.match(r'^(type|类型):(.+)$', token, re.I)
        if m:
            out['type'] = m.group(2).strip('"'); continue
        m = re.match(r'^(source|来源):(.+)$', token, re.I)
        if m:
            out['source'] = m.group(2).strip('"'); continue
        m = re.match(r'^(category|分类):(.+)$', token, re.I)
        if m:
            out['category'] = m.group(2).strip('"'); continue
        m = re.match(r'^(after|since):(.+)$', token, re.I)
        if m:
            try:
                out['after'] = validate_date(m.group(2).strip('"'))
            except ValueError:
                raise ValueError('after 后面要跟日期，格式 YYYY-MM-DD。')
            continue
        m = re.match(r'^(before|until):(.+)$', token, re.I)
        if m:
            try:
                out['before'] = validate_date(m.group(2).strip('"'))
            except ValueError:
                raise ValueError('before 后面要跟日期，格式 YYYY-MM-DD。')
            continue
        m = re.match(r'^(time|时间):(.+)$', token, re.I)
        if m:
            out['time_preset'] = m.group(2).strip('"'); continue
        m = re.match(r'^(title|标题):(.+)$', token, re.I)
        if m:
            out['title'] = m.group(2).strip('"'); continue
        parts.append(clean)
    out['text'] = ' '.join(p for p in parts if p).strip()
    return out


def preset_date_range(name, today=None):
    today = today or datetime.date.today()
    name = (name or '').strip()
    if name == '今天':
        s = today.strftime('%Y-%m-%d')
        return s, s
    if name == '近7天':
        return (today - datetime.timedelta(days=6)).strftime('%Y-%m-%d'), ''
    if name == '近30天':
        return (today - datetime.timedelta(days=29)).strftime('%Y-%m-%d'), ''
    if name == '近90天':
        return (today - datetime.timedelta(days=89)).strftime('%Y-%m-%d'), ''
    if name == '今年':
        return '%d-01-01' % today.year, ''
    return '', ''


def merge_search_filters(form, parsed):
    flt = dict(form or {})
    if parsed.get('type'):
        flt['type'] = parsed['type']
    if parsed.get('category'):
        flt['category'] = parsed['category']
    if parsed.get('tag'):
        flt['tag'] = parsed['tag']
    if parsed.get('source'):
        flt['source'] = parsed['source']
    if parsed.get('after'):
        flt['start'] = parsed['after']
    if parsed.get('before'):
        flt['end'] = parsed['before']
    if parsed.get('time_preset'):
        s, e = preset_date_range(parsed['time_preset'])
        if not s and not e:
            raise ValueError('time 只支持：今天 / 近7天 / 近30天 / 近90天 / 今年')
        if s:
            flt['start'] = s
        if e:
            flt['end'] = e
    flt['exclude'] = parsed.get('exclude') or []
    flt['title'] = parsed.get('title') or ''
    return flt


def substring_search(store, text, limit=300, exclude_ids=None):
    """精确子串兜底：标题/正文/标签/分类里直接包含该字符串的条目。"""
    text = (text or '').strip()
    if not text:
        return []
    exclude_ids = exclude_ids or set()
    low = text.lower()
    out = []
    try:
        rows = store.list_items(archived=False)
    except Exception:
        return []
    for row in rows:
        if row['id'] in exclude_ids:
            continue
        blob = ((row['title'] or '') + '\n' + (row['content'] or '') + '\n'
                + (row['tags_text'] or '') + '\n' + (row['category_name'] or ''))
        if low in blob.lower():
            item = dict(row)
            item.update({'score': 0.0, 'cosine': 0.0, 'bonus': 0.0, 'matched': [],
                         'snippet': make_snippet(row['content'], [text], 170)})
            out.append(item)
            if len(out) >= limit:
                break
    return out


ALIAS_PATH = os.path.join(HERE, '别名.json')


def load_alias_map():
    try:
        with open(ALIAS_PATH, encoding='utf-8') as fh:
            data = json.load(fh)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for key, value in data.items():
        key = str(key).strip()
        if not key:
            continue
        if isinstance(value, list):
            vals = [str(v).strip() for v in value]
        else:
            vals = [v.strip() for v in re.split(r'[,，、;；]', str(value))]
        result[key] = [v for v in vals if v]
    return result


def save_alias_map(data):
    try:
        with open(ALIAS_PATH, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except Exception:
        pass


def expand_query_with_aliases(text):
    """问题里出现了别名表里的词时，把同组的主词/别名一起带进检索。"""
    text = (text or '').strip()
    if not text:
        return text
    mapping = load_alias_map()
    if not mapping:
        return text
    low = text.lower()
    extra = []
    for key, aliases in mapping.items():
        names = [key] + list(aliases)
        if any(name and name.lower() in low for name in names):
            for name in names:
                if name and name.lower() not in low and name not in extra:
                    extra.append(name)
    return (text + ' ' + ' '.join(extra)).strip() if extra else text


VIEWS_PATH = os.path.join(HERE, '视图.json')


def load_views():
    try:
        with open(VIEWS_PATH, encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_views(data):
    try:
        with open(VIEWS_PATH, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except Exception:
        pass


def build_link_graph(store):
    """扫描 [[标题]] / [[#id]] 生成双向链接图：返回 (outgoing, incoming)。"""
    rows = store.list_items(archived=False)
    id_set = {r['id'] for r in rows}
    by_title = {}
    for r in rows:
        key = (r['title'] or '').strip().lower()
        if key:
            by_title.setdefault(key, []).append(r['id'])
    outgoing = {}
    incoming = {}
    for r in rows:
        blob = (r['content'] or '') + '\n' + (r['title'] or '')
        for match in WIKILINK_RE.finditer(blob):
            target = match.group(1).split('|')[0].split('#')[0].strip()
            if not target:
                continue
            if target.isdigit():
                targets = [int(target)]
            else:
                targets = by_title.get(target.lower(), [])
            for tid in targets:
                if tid != r['id'] and tid in id_set:
                    outgoing.setdefault(r['id'], set()).add(tid)
                    incoming.setdefault(tid, set()).add(r['id'])
    return outgoing, incoming


def link_summary(store, item_id):
    try:
        outgoing, incoming = build_link_graph(store)
    except Exception:
        return ''
    parts = []
    for label, ids in (('引用 →', outgoing.get(item_id)),
                       ('被引用 ←', incoming.get(item_id))):
        if not ids:
            continue
        names = []
        for tid in list(ids)[:6]:
            row = store.item(tid)
            if row:
                names.append((row['title'] or '')[:18])
        if names:
            parts.append('%s %s' % (label, '、'.join(names)))
    return '　'.join(parts)


def _add_link_neighbors(store, results, max_extra=3):
    """问答检索后处理：沿着 [[链接]] 把前几条结果的一跳邻居补进来。"""
    if not results:
        return results
    try:
        outgoing, incoming = build_link_graph(store)
    except Exception:
        return results
    have = {r['id'] for r in results}
    extras = []
    base_rel = min([r.get('relative') or 10 for r in results] or [10])
    base_rank = min([r.get('rank_score') or 0.0 for r in results] or [0.0])
    for base in results[:3]:
        for tid in list(outgoing.get(base['id'], ())) + list(incoming.get(base['id'], ())):
            if tid in have or len(extras) >= max_extra:
                continue
            row = store.item(tid)
            if not row or row['archived']:
                continue
            have.add(tid)
            extras.append({
                'id': tid, 'title': row['title'], 'content': row['content'],
                'category_id': row['category_id'],
                'category_name': row['category_name'],
                'tags_text': row['tags_text'],
                'updated_at': row['updated_at'],
                'created_at': row['created_at'],
                'starred': row['starred'],
                'score': 0.0, 'cosine': 0.0, 'bonus': 0.0, 'matched': [],
                'snippet': make_snippet(row['content'], [], 170),
                'via': '链接',
                'rank_score': base_rank * 0.6,
                'relative': max(1, int(base_rel * 0.7)),
            })
    if extras:
        return results[:3] + extras + results[3:]
    return results


GENERIC_LINK_TAGS = {'视频', '图片', '书籍', '图文', '待整理', '日记', '待办'}


def _is_generic_tag(tag):
    tag = str(tag or '').strip()
    if not tag or tag in GENERIC_LINK_TAGS:
        return True
    if re.match(r'^\d{4}-\d{2}-\d{2}', tag):
        return True
    if tag.startswith(REMINDER_PREFIX):
        return True
    return False


def item_memory_type(tags):
    """条目的记忆类型：优先看显式标签 类型#xxx，其次按常见标签推断。"""
    tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
    for tag in tags:
        if tag.startswith('类型#'):
            return tag[3:]
    if any(t.startswith(REMINDER_PREFIX) for t in tags):
        return '待办'
    if any(t in tags for t in ('方法', '技巧', '教程', '干货')):
        return '方法'
    if '故事' in tags:
        return '故事'
    if '观点' in tags:
        return '观点'
    if '偏好' in tags:
        return '偏好'
    if '教训' in tags:
        return '教训'
    if DIARY_TAG in tags:
        return '日记'
    return '事实'


def guess_question_types(question):
    """从问句猜用户想要哪类记忆（方法/待办/偏好/教训/故事/观点）。"""
    q = question or ''
    wanted = set()
    if re.search(r'怎么|如何|怎样|步骤|方法|技巧|教程|咋办|怎么办|攻略', q):
        wanted.add('方法')
    if re.search(r'什么时候|几号|截止|到期|时间|安排|提醒|待办|计划|要做|该做|日程', q):
        wanted.add('待办')
    if re.search(r'喜欢|偏好|习惯|口味|讨厌|最爱|倾向于', q):
        wanted.add('偏好')
    if re.search(r'教训|踩坑|失败|错误|避坑', q):
        wanted.add('教训')
    if re.search(r'故事|案例|例子|经历|事件', q):
        wanted.add('故事')
    if re.search(r'观点|看法|认为|评价', q):
        wanted.add('观点')
    return wanted


def spreading_activation(store, seeds, exclude=None, max_hops=2, decay=0.55,
                         threshold=0.08, max_nodes=40):
    """记忆式召回：从种子条目出发，沿 显式链接 / 同标签 / 同分类 扩散激活。
    每跳乘 decay 衰减，低于 threshold 停；返回 [(item_id, activation)]（不含种子/排除项）。"""
    exclude = set(exclude or ())
    try:
        rows = store.list_items(archived=False)
    except Exception:
        return []
    by_id = {r['id']: r for r in rows}
    tag_index = {}
    cat_index = {}
    for r in rows:
        for tag in [t.strip() for t in (r['tags_text'] or '').split(',') if t.strip()]:
            if _is_generic_tag(tag):
                continue
            tag_index.setdefault(tag, []).append(r['id'])
        if r['category_id']:
            cat_index.setdefault(r['category_id'], []).append(r['id'])
    try:
        outgoing, incoming = build_link_graph(store)
    except Exception:
        outgoing, incoming = {}, {}

    cache = {}

    def neighbors_of(item_id):
        if item_id in cache:
            return cache[item_id]
        out = {}
        for tid in outgoing.get(item_id, ()):
            out[tid] = max(out.get(tid, 0.0), 1.0)
        for tid in incoming.get(item_id, ()):
            out[tid] = max(out.get(tid, 0.0), 1.0)
        row = by_id.get(item_id)
        if row is not None:
            tags = [t.strip() for t in (row['tags_text'] or '').split(',') if t.strip()]
            for tag in tags:
                if _is_generic_tag(tag):
                    continue
                peers = tag_index.get(tag, [])
                if len(peers) < 2 or len(peers) > 400:
                    continue
                weight = 0.55 if len(peers) <= 20 else (0.32 if len(peers) <= 100 else 0.15)
                for pid in peers[:15]:
                    if pid != item_id:
                        out[pid] = max(out.get(pid, 0.0), weight)
            cid = row['category_id']
            if cid:
                for pid in cat_index.get(cid, [])[:8]:
                    if pid != item_id:
                        out[pid] = max(out.get(pid, 0.0), 0.18)
        cache[item_id] = out
        return out

    activation = {}
    frontier = {}
    for sid, score in (seeds or {}).items():
        try:
            score = float(score)
        except (TypeError, ValueError):
            continue
        if score > 0:
            frontier[sid] = score
            activation[sid] = score
    for _hop in range(max(1, int(max_hops))):
        next_frontier = {}
        for nid, act in frontier.items():
            for nb, weight in neighbors_of(nid).items():
                if nb in activation or nb in exclude:
                    continue
                gain = act * weight * decay
                if gain < threshold:
                    continue
                if gain > next_frontier.get(nb, 0.0):
                    next_frontier[nb] = gain
            if len(activation) + len(next_frontier) >= max_nodes:
                break
        if not next_frontier:
            break
        activation.update(next_frontier)
        frontier = next_frontier
    result = [(nid, act) for nid, act in activation.items()
              if nid not in seeds and nid not in exclude]
    result.sort(key=lambda x: -x[1])
    return result


GAPS_PATH = os.path.join(HERE, '知识缺口.json')


def load_gaps():
    try:
        with open(GAPS_PATH, encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_gaps(data):
    try:
        with open(GAPS_PATH, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except Exception:
        pass


def record_knowledge_gap(question):
    q = normalize_space(question)[:120]
    if not q:
        return
    data = load_gaps()
    entry = data.get(q)
    if not isinstance(entry, dict):
        entry = {'question': q, 'count': 0, 'first': now_text()}
    entry['count'] = int(entry.get('count') or 0) + 1
    entry['last'] = now_text()
    entry.setdefault('first', now_text())
    data[q] = entry
    save_gaps(data)


def smalltalk_reply(question):
    """寒暄/闲聊识别：是问候类就直接回一句，不去检索资料、不显示依据。"""
    text = re.sub(r'[\s?？!！。.,，~～…ー―\-]+', '', (question or '').strip()).lower()
    if not text or len(text) > 12:
        return ''
    if (text in ('在吗', '在不在', '在么', '在嘛', '在不在呀', '在呀', '在')
            or (text.startswith(('在吗', '在不在', '在么', '在嘛'))
                and len(text) <= 6)):
        return '在的，有什么想问的尽管说。'
    if text in ('你好', '您好', '嗨', '哈喽', 'hi', 'hello', 'hey',
                '早上好', '上午好', '中午好', '下午好', '晚上好', '早安', '晚安'):
        return '你好，想查什么直接问我就行。'
    if text in ('谢谢', '多谢', '感谢', '谢了', '辛苦了', '好的', '好', '嗯', '嗯嗯', 'ok'):
        return '不客气，有需要随时问。'
    if text in ('你是谁', '你叫什么', '你叫什么名字', '你是什么', '你能做什么'):
        return '我是你的知识仓库助手：优先参考你存的资料回答，资料不够时也会自己作答（模型支持联网时也可以联网搜索）。'
    if text in ('再见', '拜拜', 'bye', '回头见'):
        return '好的，回头见。'
    return ''


UNDERSTAND_PROMPT = (
    '你是个人知识库的检索助手。用户提了一个问题，请先做四件事：\n'
    '1. 判断是不是纯寒暄（打招呼、道谢、告别、问你是谁等，没有真正想查的内容）；\n'
    '2. 不是寒暄的话，设想这个问题最可能出现的具体情景（越具体越好，比如“晚上躺下很久睡不着、'
    '第二天没精神”），再点出用户真正要解决的根本问题（比如“怎么改善睡眠、调整作息”）；\n'
    '3. 给出 4~8 个能帮知识库检索到相关资料的中文提醒词：同义词、上位词、相关概念、具体表现都行，'
    '要有区分度，不要“知识”“信息”这种空泛词，也不要原样照抄问题。\n'
    '4. 判断用户是不是在明确要求“到某个时间提醒我做某事”（例如“6天后提醒我买火车票”“明天下午3点提醒我开会”）。'
    '如果是：reminder_title 填要提醒的事（简短，如“买火车票”），reminder_time 按上面给出的今天日期推算，'
    '格式 YYYY-MM-DD HH:MM（用户没说几点就默认 09:00）；如果不是设置提醒请求，两个都填空字符串。'
    '只在用户确实要求提醒时才填，像“怎么设置提醒”这种疑问句不算。\n'
    '只输出 JSON：{"smalltalk": "", "scene": "具体情景（一句话）", "root": "根本问题（一句话）", '
    '"hints": ["提醒词1", "提醒词2"], "reminder_title": "", "reminder_time": ""}\n'
    '如果是寒暄，只输出：{"smalltalk": "一句简短自然的回复", "scene": "", "root": "", "hints": [], '
    '"reminder_title": "", "reminder_time": ""}'
)


def understand_query(question, ollama=None, config=None, model=None):
    """提交时让模型先过一遍：识别寒暄；想清具体情景与根本问题；给出检索提醒词。"""
    result = {'smalltalk': '', 'scene': '', 'root': '', 'hints': [],
              'reminder_title': '', 'reminder_time': ''}
    question = (question or '').strip()
    if not question or (ollama is None and not config):
        return result
    today = datetime.date.today()
    weekday = '星期' + '一二三四五六日'[today.weekday()]
    messages = [{'role': 'user',
                 'content': '今天的日期是 %s（%s）。\n\n' % (today.strftime('%Y-%m-%d'), weekday)
                 + UNDERSTAND_PROMPT + '\n\n用户的问题：' + question}]
    try:
        if config:
            text = api_chat(messages, config=config, json_mode=True,
                            temperature=0.1, max_tokens=480, timeout=60)
        else:
            text = ollama.chat(messages, json_mode=True, temperature=0.1,
                               num_predict=360, timeout=120, model=model)
        data = load_json_from_text(text)
    except Exception:
        return result
    if not isinstance(data, dict):
        return result
    smalltalk = str(data.get('smalltalk') or '').strip()
    raw_hints = data.get('hints') or []
    if isinstance(raw_hints, str):
        raw_hints = re.split(r'[,，、;；\s]+', raw_hints)
    hints = []
    for value in raw_hints:
        hint = re.sub(r'\s+', '', str(value)).strip('，,。.;；、')
        if not hint or hint == question:
            continue
        if 1 <= len(hint) <= 16 and hint not in hints:
            hints.append(hint)
        if len(hints) >= 8:
            break
    result['smalltalk'] = smalltalk[:120]
    result['scene'] = str(data.get('scene') or '').strip()[:120]
    result['root'] = str(data.get('root') or '').strip()[:120]
    result['hints'] = [] if smalltalk else hints
    if not smalltalk:
        rtitle = str(data.get('reminder_title') or '').strip()[:60]
        rtime_raw = str(data.get('reminder_time') or '').strip()
        if rtitle and rtime_raw:
            try:
                result['reminder_time'] = validate_reminder(rtime_raw)
                result['reminder_title'] = rtitle
            except ValueError:
                pass
    return result


_REMINDER_ACTION_RE = re.compile(r'(?:提醒|叫|喊|通知)我')
_CN_DIGITS = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
              '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}


def _cn_to_int(text):
    text = str(text or '').strip()
    if text.isdigit():
        return int(text)
    if text == '十':
        return 10
    if '十' in text:
        left, _sep, right = text.partition('十')
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones if left or right else 10
    if len(text) == 1 and text in _CN_DIGITS:
        return _CN_DIGITS[text]
    return None


def parse_reminder_request(question, understanding=None, today=None):
    """识别“X 天后 / 明天 / 某月某日 … 提醒我做 Y”。
    优先用模型预审给的 reminder_time / reminder_title；模型没给就用规则推算。
    返回 {'title', 'time', 'content'}；不是设置提醒的请求返回 None。"""
    q = normalize_space(question or '')
    if not q or not _REMINDER_ACTION_RE.search(q):
        return None
    today_d = today or datetime.date.today()
    today_text = today_d.strftime('%Y-%m-%d')
    if isinstance(understanding, dict):
        mt = str(understanding.get('reminder_time') or '').strip()
        mtitle = str(understanding.get('reminder_title') or '').strip()
        if mt and mtitle:
            try:
                vt = validate_reminder(mt)
                if vt[:10] >= today_text:
                    if len(vt) == 10:
                        vt = vt + ' 09:00'
                    return {'title': mtitle[:60], 'time': vt,
                            'content': '来自问答的提醒：' + q}
            except ValueError:
                pass
    target = None
    m = re.search(r'(\d+|[一二两三四五六七八九十]+)\s*天后', q)
    if m:
        n = _cn_to_int(m.group(1))
        if n is not None:
            target = today_d + datetime.timedelta(days=n)
    if target is None:
        for word, delta in (('大后天', 3), ('后天', 2), ('明天', 1), ('明日', 1),
                            ('今天', 0), ('今日', 0)):
            if word in q:
                target = today_d + datetime.timedelta(days=delta)
                break
    if target is None:
        m = re.search(r'(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*[日号]?', q)
        if m:
            try:
                target = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                target = None
    if target is None:
        m = re.search(r'(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]', q)
        if m:
            try:
                target = datetime.date(today_d.year, int(m.group(1)), int(m.group(2)))
                if target < today_d:
                    target = datetime.date(today_d.year + 1, int(m.group(1)), int(m.group(2)))
            except ValueError:
                target = None
    if target is None:
        return None
    hour, minute = 9, 0
    tm = re.search(r'(上午|早上|早晨|中午|下午|傍晚|晚上|夜里)?\s*(\d{1,2})\s*(?:[:：]|点|时)\s*(\d{1,2})?', q)
    if tm:
        period = tm.group(1) or ''
        h = int(tm.group(2))
        mi = int(tm.group(3) or 0)
        if not tm.group(3) and re.search(r'[点时]\s*半', q):
            mi = 30
        if period in ('下午', '傍晚', '晚上', '夜里') and h < 12:
            h += 12
        if period == '中午' and h < 11:
            h += 12
        if 0 <= h <= 23 and 0 <= mi <= 59:
            hour, minute = h, mi
    else:
        if '下午' in q:
            hour = 15
        elif '晚上' in q or '夜里' in q:
            hour = 20
        elif '中午' in q:
            hour = 12
    when = '%s %02d:%02d' % (target.strftime('%Y-%m-%d'), hour, minute)
    title = ''
    mm = re.search(r'(?:提醒|叫|喊|通知)我(?:一下)?[，,:：\s]*(.+)$', q)
    if mm:
        title = mm.group(1).strip(' ，,。.!！?？;；')
    if not title:
        title = q[:40]
    return {'title': title[:60] or '待办', 'time': when,
            'content': '来自问答的提醒：' + q}


def build_retrieval_query(question, understanding):
    """原问题 + 模型给的提醒词，一起拿去做检索。"""
    hints = [h for h in ((understanding or {}).get('hints') or []) if h]
    if not hints:
        return question
    return (question + ' ' + ' '.join(hints[:8])).strip()


def describe_understanding(understanding):
    understanding = understanding or {}
    parts = []
    if understanding.get('scene'):
        parts.append('情景：' + understanding['scene'])
    if understanding.get('root'):
        parts.append('根本问题：' + understanding['root'])
    if understanding.get('hints'):
        parts.append('提醒词：' + '、'.join(understanding['hints']))
    return '\n'.join(parts)


_MD_INLINE_RE = re.compile(r'(\*\*.+?\*\*|__.+?__|`[^`]+`|【\d+】)')


def _md_inline_insert(widget, line, base_tags=()):
    """把一行里的 **加粗**、__加粗__、`行内代码`、【1】引用 转成带样式的片段插入 Text。"""
    base_tags = tuple(base_tags)
    heading = any(t in base_tags for t in ('md_h1', 'md_h2', 'md_h3'))
    pos = 0
    for match in _MD_INLINE_RE.finditer(line):
        if match.start() > pos:
            widget.insert('end', line[pos:match.start()], base_tags)
        token = match.group(0)
        if token[:2] in ('**', '__') and token[-2:] == token[:2] and len(token) > 4:
            widget.insert('end', token[2:-2],
                          base_tags if heading else base_tags + ('md_bold',))
        elif token.startswith('`') and token.endswith('`') and len(token) > 2:
            widget.insert('end', token[1:-1], base_tags + ('md_inline_code',))
        else:
            widget.insert('end', token, base_tags + ('md_cite',))
        pos = match.end()
    if pos < len(line):
        widget.insert('end', line[pos:], base_tags)


def insert_markdown(widget, text, base=()):
    """把模型回答里的 Markdown 排成聊天消息的样子：加粗、标题、• 列表、有序列表、代码块、
    引用块、分隔线、表格、行内代码和【n】引用标色。"""
    lines = str(text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')
    base = tuple(base)
    in_code = False
    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith('```'):
            in_code = not in_code
            continue
        if in_code:
            widget.insert('end', (raw if raw else ' ') + '\n', base + ('md_code',))
            continue
        if re.match(r'^\s*([-*_])\1{2,}\s*$', line):
            widget.insert('end', '─' * 42 + '\n', base + ('md_rule',))
            continue
        m = re.match(r'^(#{1,6})\s+(.*)$', stripped)
        if m:
            level = len(m.group(1))
            tag = 'md_h1' if level == 1 else ('md_h2' if level == 2 else 'md_h3')
            _md_inline_insert(widget, m.group(2).strip(), base + (tag,))
            widget.insert('end', '\n')
            continue
        m = re.match(r'^([ \t]*)[-*+•]\s+(.*)$', line)
        if m:
            indent = m.group(1).replace('\t', '  ')
            widget.insert('end', indent + '• ', base + ('md_bullet',))
            _md_inline_insert(widget, m.group(2), base)
            widget.insert('end', '\n')
            continue
        m = re.match(r'^([ \t]*)(\d+)[.)、]\s*(.*)$', line)
        if m:
            widget.insert('end', m.group(1) + m.group(2) + '. ',
                          base + ('md_bold',))
            _md_inline_insert(widget, m.group(3), base)
            widget.insert('end', '\n')
            continue
        m = re.match(r'^\s*>\s?(.*)$', line)
        if m:
            widget.insert('end', '│ ', base + ('md_quote',))
            _md_inline_insert(widget, m.group(1), base + ('md_quote',))
            widget.insert('end', '\n')
            continue
        if stripped.startswith('|') and stripped.endswith('|') and stripped.count('|') >= 2:
            cells = [c.strip() for c in stripped.strip('|').split('|')]
            if any(cells) and all(re.match(r'^:?-{2,}:?$', c) for c in cells if c):
                continue
            _md_inline_insert(widget, ' ｜ '.join(cells), base)
            widget.insert('end', '\n')
            continue
        _md_inline_insert(widget, line, base)
        widget.insert('end', '\n')


def build_context(results, max_items=6, max_chars=1400):
    blocks = []
    for index, item in enumerate(results[:max_items], 1):
        content = (item['content'] or '').strip()
        if len(content) > max_chars:
            content = content[:max_chars] + '…'
        flag = '（⚠已过时，仅作历史参考）' if is_stale(tags_of_row(item)) else ''
        blocks.append('【%d】%s%s\n分类：%s｜标签：%s\n%s' % (
            index, item['title'], flag, item['category_name'] or '收件箱',
            item['tags_text'] or '无', content))
    return '\n\n'.join(blocks)


CONFLICT_PROMPT = (
    '你是资料管理员。知识库里有两条记录，可能讲同一件事。\n\n'
    '记录A（编号 %s）：\n标题：%s\n内容：%s\n\n'
    '记录B（编号 %s）：\n标题：%s\n内容：%s\n\n'
    '请判断：\n'
    '1. 两条是否在讲同一件事，而且信息互相矛盾（日期时间、数字、名单、做法、结论不一致；'
    '互相补充不算矛盾）；\n'
    '2. 如果矛盾，哪一条已经过时？依据内容里的发布日期/生效日期、'
    '“调整/改为/延期/最新”等措辞，以及条目的录入时间——越新的越可信；\n'
    '3. 过时的那条里哪些具体信息已经过时？\n'
    '只输出 JSON：{"conflict": true 或 false, "stale": "A" 或 "B" 或 "", '
    '"reason": "一句话说明依据", "stale_points": "过时的具体信息"}'
)


def judge_conflict_pair(ollama, config, row_a, row_b, model=None):
    prompt = CONFLICT_PROMPT % (
        row_a['id'], (row_a['title'] or '')[:80], (row_a['content'] or '')[:900],
        row_b['id'], (row_b['title'] or '')[:80], (row_b['content'] or '')[:900])
    if config:
        text = api_chat([{'role': 'user', 'content': prompt}], config=config,
                        json_mode=True, temperature=0.1, max_tokens=500,
                        timeout=120)
    else:
        text = ollama.chat([{'role': 'user', 'content': prompt}],
                           json_mode=True, num_predict=500, timeout=240,
                           model=model)
    data = load_json_from_text(text)
    if not isinstance(data, dict):
        return {'conflict': False}
    stale = str(data.get('stale') or '').strip().upper()[:1]
    conflict = data.get('conflict')
    if isinstance(conflict, str):
        conflict = conflict.strip().lower() in ('true', 'yes', '1', '是')
    if conflict and stale in ('A', 'B'):
        return {'conflict': True, 'stale': stale,
                'reason': str(data.get('reason') or '')[:200],
                'stale_points': str(data.get('stale_points') or '')[:300]}
    return {'conflict': False}


DATE_LIKE_RE = re.compile(
    r'\d{4}\s*[-年./]\s*\d{1,2}\s*[-月./]\s*\d{1,2}|\d{1,2}\s*月\s*\d{1,2}\s*日')


def find_conflict_candidates(store, max_items=1500, max_pairs=12):
    """找可能互相矛盾的条目对：共享稀有词多、带日期数字、且不是重复内容。

    返回 [(rowA, rowB, 0.0)]，由模型进一步判断到底谁过时。
    """
    rows = [r for r in store.list_items(archived=False)[:max_items]
            if (r['content'] or '').strip() and not is_stale(tags_of_row(r))]
    if len(rows) < 2:
        return []

    def norm_text(text):
        return re.sub(r'\s+', '', (text or '').lower())

    def gram_set(row):
        text = norm_text((row['title'] or '') + (row['content'] or ''))[:1500]
        return {text[i:i + 3] for i in range(len(text) - 2)}

    bodies = {r['id']: norm_text(r['content'])[:1500] for r in rows}
    grams = {r['id']: gram_set(r) for r in rows}
    df = {}
    for values in grams.values():
        for gram in values:
            df[gram] = df.get(gram, 0) + 1

    rare_grams = {g for g, count in df.items() if count <= 3}
    postings = {}
    for item_id, values in grams.items():
        for gram in values & rare_grams:
            postings.setdefault(gram, []).append(item_id)
    pair_counts = {}
    for ids in postings.values():
        if len(ids) < 2:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                key = (ids[i], ids[j]) if ids[i] < ids[j] else (ids[j], ids[i])
                pair_counts[key] = pair_counts.get(key, 0) + 1

    by_id = {r['id']: r for r in rows}
    scored = []
    for (id_a, id_b), rare in pair_counts.items():
        if rare < 6 or rare > 150:
            continue
        ratio = rare / max(1, min(len(grams[id_a]), len(grams[id_b])))
        if ratio > 0.8:
            continue
        body_a, body_b = bodies[id_a], bodies[id_b]
        if body_a and body_b and (body_a in body_b or body_b in body_a):
            continue
        row_a, row_b = by_id[id_a], by_id[id_b]
        score = min(rare, 60)
        if (DATE_LIKE_RE.search(row_a['content'] or '')
                and DATE_LIKE_RE.search(row_b['content'] or '')):
            score += 100
        if (re.search(r'\d', row_a['content'] or '')
                and re.search(r'\d', row_b['content'] or '')):
            score += 40
        scored.append((score, row_a, row_b))
    scored.sort(key=lambda entry: -entry[0])

    used = {}
    picked = []
    for _score, row_a, row_b in scored:
        if used.get(row_a['id'], 0) >= 2 or used.get(row_b['id'], 0) >= 2:
            continue
        used[row_a['id']] = used.get(row_a['id'], 0) + 1
        used[row_b['id']] = used.get(row_b['id'], 0) + 1
        picked.append((row_a, row_b, 0.0))
        if len(picked) >= max_pairs:
            break
    return picked


def ai_answer(question, results, config=None, max_items=6):
    import requests
    config = config or ai_config()
    if not config:
        raise RuntimeError('没有配置 AI Key。设置 DEEPSEEK_API_KEY 或 OPENAI_API_KEY 后重试。')
    context = build_context(results, max_items=max_items) if results else ''
    payload = {
        'model': config['model'],
        'messages': [
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {'role': 'user', 'content': '资料：\n%s\n\n问题：%s' % (context, question)},
        ],
        'temperature': 0.2,
        'max_tokens': 900,
        'stream': False,
    }
    resp = requests.post(config['base'] + '/chat/completions',
                         headers={'Authorization': 'Bearer ' + config['key'],
                                  'Content-Type': 'application/json'},
                         json=payload, timeout=90)
    if resp.status_code != 200:
        detail = (resp.text or '').strip()[:500]
        raise RuntimeError('AI 接口 HTTP %s：%s' % (resp.status_code, detail))
    data = resp.json()
    try:
        return data['choices'][0]['message']['content'].strip()
    except (KeyError, IndexError, TypeError):
        raise RuntimeError('AI 返回格式看不懂：%s' % (str(data)[:400]))



# ------------------------------------------------------------------ 本地模型（Ollama）
def build_rerank_prompt(question, candidates, snippet_chars=150, context=''):
    lines = []
    for index, item in enumerate(candidates, 1):
        snippet = re.sub(r'\s+', ' ', item.get('content') or '')[:snippet_chars]
        meta = '｜'.join(x for x in (item.get('category_name') or '收件箱',
                                      item.get('tags_text') or '') if x)
        lines.append('%d. %s｜%s｜%s' % (
            index, item.get('title') or '未命名', meta, snippet))
    background = ''
    if context:
        background = '\n问题背景分析（帮你理解真实需求，不是资料）：\n%s\n' % context
    return (
        '问题：%s\n%s候选资料：\n%s\n'
        '任务：先筛掉不相关的，再排序。\n'
        '第一步【筛掉】：逐条判断，凡是只是字面提到同一个词、属于同一大类、泛泛相关、'
        '答非所问、或对解决根本问题没有帮助的，把编号放进 drop；\n'
        '第二步【排序】：真正能直接帮上忙的，按相关度从高到低放进 ranking，最多 5 个；\n'
        '全部都不相关时，ranking 为空数组，drop 列出全部编号。\n'
        '每个编号只能出现在 ranking 或 drop 其中一个里，不要漏掉任何编号。\n'
        '只输出 JSON：{"ranking":[编号],"drop":[编号],"reason":"一句话"}'
        % (question, background, '\n'.join(lines))
    )


def parse_rerank_reply(text, count):
    data = load_json_from_text(text)
    ranking = []
    for value in data.get('ranking') or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= count and number not in ranking:
            ranking.append(number)
    drop = []
    for value in data.get('drop') or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= count and number not in ranking and number not in drop:
            drop.append(number)
    return ranking, str(data.get('reason', '')).strip(), drop


def api_rerank(config, question, candidates, max_candidates=10, snippet_chars=150,
               context=''):
    """用云端 API 模型做重排（提示词和解析与本地重排完全一致）。"""
    candidates = list(candidates)[:max_candidates]
    if not candidates:
        return [], '', []
    prompt = build_rerank_prompt(question, candidates, snippet_chars, context)
    text = api_chat([{'role': 'user', 'content': prompt}], config=config,
                    json_mode=True, temperature=0.0, max_tokens=400, timeout=120)
    return parse_rerank_reply(text, len(candidates))


class OllamaError(RuntimeError):
    pass


def api_classify(config, title, content, categories, existing_tags=None):
    import requests
    categories = [c for c in categories if c]
    prompt = (
        '把下面的知识点分到一个分类，并给 1-3 个标签。\n'
        '分类只能从这些里选：%s。拿不准就选“其他”，并把 confidence 设低。\n'
        '知识点标题：%s\n知识点正文：%s\n'
        '只输出 JSON：{"category":"分类名","tags":["标签1","标签2"],"confidence":0.0}'
        % ('、'.join(categories), title or '（无）', (content or '')[:900])
    )
    payload = {
        'model': config['model'],
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0.1,
        'max_tokens': 300,
        'stream': False,
        'response_format': {'type': 'json_object'},
    }
    headers = {'Authorization': 'Bearer ' + config['key'],
               'Content-Type': 'application/json'}
    url = config['base'] + '/chat/completions'
    resp = requests.post(url, headers=headers, json=payload, timeout=60)
    if resp.status_code == 400:
        payload.pop('response_format', None)
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
    if resp.status_code != 200:
        raise RuntimeError('API HTTP %s：%s' % (resp.status_code, (resp.text or '')[:300]))
    text = resp.json()['choices'][0]['message']['content']
    data = load_json_from_text(text)
    category = str(data.get('category', '')).strip()
    tags = []
    for tag in data.get('tags') or []:
        tag = str(tag).strip()
        if tag and tag not in tags:
            tags.append(tag[:20])
    try:
        confidence = float(data.get('confidence', 0) or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    return {'category': category, 'tags': tags[:4],
            'confidence': max(0.0, min(1.0, confidence))}


def _strip_think(text):
    return re.sub(r'<think.*?</think\s*>', '', text or '', flags=re.S | re.I).strip()


def load_json_from_text(text):
    """从模型输出里抠出第一个 JSON（兼容 ```json 围栏和前后废话）。"""
    text = _strip_think(text)
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        pass
    for pattern in (r'\{.*\}', r'\[.*\]'):
        match = re.search(pattern, text, re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except (ValueError, TypeError):
                continue
    raise ValueError('模型没有返回可解析的 JSON：%s' % text[:300])


class OllamaClient:
    def __init__(self, base=None, chat_model=None, embed_model=None, autostart=True):
        base = base or os.environ.get('OLLAMA_HOST') or 'http://127.0.0.1:11434'
        if not base.startswith('http'):
            base = 'http://' + base
        self.base = base.rstrip('/')
        self.chat_model = chat_model or ''
        self.embed_model = embed_model or 'bge-m3:latest'
        self.autostart = autostart
        self.keep_alive = '30m'
        self.last_error = None
        self._models_cache = None
        self._started = False

    def models(self, timeout=3):
        import requests
        resp = requests.get(self.base + '/api/tags', timeout=timeout)
        resp.raise_for_status()
        names = [m.get('name') for m in resp.json().get('models', []) if m.get('name')]
        self._models_cache = names
        return names

    def _find_exe(self):
        found = shutil.which('ollama')
        if found:
            return found
        local = os.environ.get('LOCALAPPDATA')
        if local:
            candidate = os.path.join(local, 'Programs', 'Ollama', 'ollama.exe')
            if os.path.isfile(candidate):
                return candidate
        return None

    def ensure(self, timeout=25):
        """确保 Ollama 在跑；必要时启动 `ollama serve`。返回模型名列表。"""
        try:
            return self.models(timeout=2)
        except Exception as exc:
            self.last_error = str(exc)
        if not self.autostart or self._started:
            raise OllamaError('Ollama 没连上（%s）。先在终端运行 `ollama serve`。' % self.last_error)
        exe = self._find_exe()
        if not exe:
            raise OllamaError('找不到 ollama.exe，也没有连上 API。请先启动 Ollama。')
        try:
            self._started = True
            subprocess.Popen([exe, 'serve'], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            raise OllamaError('启动 ollama serve 失败：%s' % exc)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.8)
            try:
                return self.models(timeout=2)
            except Exception:
                continue
        raise OllamaError('Ollama 启动超时。请手动运行 `ollama serve` 后重试。')

    def resolve_chat_model(self, preferred=None):
        names = self.ensure()
        preferred = preferred or self.chat_model
        if preferred in names:
            return preferred
        for needle in ('qwen3.5', 'qwen3', 'qwen'):
            for name in names:
                if needle in name.lower():
                    return name
        if names:
            return names[0]
        raise OllamaError('Ollama 里没有模型。先 `ollama pull qwen3.5:9b`。')

    def resolve_embed_model(self, preferred=None):
        names = self._models_cache or self.ensure()
        preferred = preferred or self.embed_model
        if preferred in names:
            return preferred
        for needle in ('bge-m3', 'bge', 'embed', 'nomic'):
            for name in names:
                if needle in name.lower():
                    return name
        return None

    def chat(self, messages, json_mode=False, temperature=0.1, num_predict=400,
             timeout=180, model=None, num_ctx=None):
        import requests
        model = model or self.resolve_chat_model()
        payload = {
            'model': model,
            'messages': messages,
            'stream': False,
            'think': False,
            'keep_alive': self.keep_alive,
            'options': {'temperature': float(temperature),
                        'num_predict': int(num_predict),
                        'num_ctx': int(num_ctx or os.environ.get('KB_NUM_CTX', '8192'))},
        }
        if json_mode:
            payload['format'] = 'json'
        url = self.base + '/api/chat'
        resp = requests.post(url, json=payload, timeout=timeout)
        if resp.status_code == 400 and 'think' in (resp.text or '').lower():
            payload.pop('think', None)
            resp = requests.post(url, json=payload, timeout=timeout)
        if resp.status_code != 200:
            raise OllamaError('Ollama HTTP %s：%s' % (resp.status_code, (resp.text or '')[:400]))
        data = resp.json()
        try:
            content = data['message']['content']
        except (KeyError, TypeError):
            raise OllamaError('Ollama 返回格式看不懂：%s' % str(data)[:300])
        return _strip_think(content)

    def embed(self, texts, timeout=180):
        import requests
        if not texts:
            return []
        model = self.resolve_embed_model()
        if not model:
            raise OllamaError('没有可用的 embedding 模型（建议 `ollama pull bge-m3`）。')
        payload = {'model': model, 'input': list(texts), 'keep_alive': self.keep_alive}
        resp = requests.post(self.base + '/api/embed', json=payload, timeout=timeout)
        if resp.status_code == 404:
            # 老版本 Ollama 的 /api/embeddings 一次只收一条
            out = []
            for text in texts:
                r = requests.post(self.base + '/api/embeddings',
                                  json={'model': model, 'prompt': text}, timeout=timeout)
                if r.status_code != 200:
                    raise OllamaError('Ollama embeddings HTTP %s：%s' % (
                        r.status_code, (r.text or '')[:300]))
                out.append(r.json()['embedding'])
            return out
        if resp.status_code != 200:
            raise OllamaError('Ollama embed HTTP %s：%s' % (
                resp.status_code, (resp.text or '')[:400]))
        data = resp.json()
        embs = data.get('embeddings')
        if not embs or len(embs) != len(texts):
            raise OllamaError('Ollama 返回的向量数量不对。')
        return embs

    # ---- 分类
    def classify(self, title, content, categories, existing_tags=None, model=None):
        categories = [c for c in categories if c]
        prompt = (
            '把下面的知识点分到一个分类，并给 1-3 个标签。\n'
            '分类只能从这些里选：%s。拿不准就选“其他”，并把 confidence 设低。\n'
            '知识点标题：%s\n知识点正文：%s\n'
            '只输出 JSON：{"category":"分类名","tags":["标签1","标签2"],"confidence":0.0}'
            % ('、'.join(categories), title or '（无）', (content or '')[:900])
        )
        text = self.chat([{'role': 'user', 'content': prompt}],
                         json_mode=True, num_predict=220, timeout=180,
                         model=model)
        data = load_json_from_text(text)
        category = str(data.get('category', '')).strip()
        tags = []
        for tag in data.get('tags') or []:
            tag = str(tag).strip()
            if tag and tag not in tags:
                tags.append(tag[:20])
        try:
            confidence = float(data.get('confidence', 0) or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        return {'category': category, 'tags': tags[:4],
                'confidence': max(0.0, min(1.0, confidence)), 'raw': text}

    # ---- 重排
    def rerank(self, question, candidates, max_candidates=10, snippet_chars=150,
               context='', model=None):
        candidates = list(candidates)[:max_candidates]
        if not candidates:
            return [], '', []
        prompt = build_rerank_prompt(question, candidates, snippet_chars, context)
        text = self.chat([{'role': 'user', 'content': prompt}],
                         json_mode=True, temperature=0.0, num_predict=260,
                         timeout=180, model=model)
        return parse_rerank_reply(text, len(candidates))

    # ---- 依据资料回答
    def answer(self, question, results, max_items=5):
        context = (build_context(results, max_items=max_items, max_chars=900)
                   if results and max_items > 0 else '')
        prompt = (
            '你是用户的个人知识库助手。优先参考已有资料，允许联网搜索以及自主回答：'
            '资料不足或没有相关资料时，不必局限于资料，可以结合你自己的知识自主回答'
            '（当前模型或接口支持联网时也可以联网搜索核实）。'
            '引用资料时用【1】【2】标在句末；属于你自己知识或联网得到的内容，请明确标注'
            '“（自主回答）”或“（联网搜索）”，不要伪装成资料里的内容。'
            '标了「⚠已过时」的资料只作历史参考，不要采用其中被后续记录更新的信息。'
            '用中文分点回答，用简洁自然的聊天语气。'
            '不要在回答末尾自行罗列参考资料或链接清单（程序会在最后单独列出引用依据）。'
            '你不能自己设置闹钟或定时提醒；若用户要求提醒而系统没有说明已创建，请让用户用「＋随手记」里的待办（设置提醒）来建。\n\n'
            '（资料为空表示知识库里没有检索到相关资料，请直接自主回答。）\n\n'
            '资料：\n%s\n\n问题：%s'
            % (context, question)
        )
        return self.chat([{'role': 'user', 'content': prompt}],
                        json_mode=False, num_predict=700, timeout=300)


class SemanticIndex:
    """bge-m3 向量索引。每个线程用自己的 sqlite 连接，不抢 UI 连接。"""

    def __init__(self, store, client):
        self.store = store
        self.client = client
        self.model = client.embed_model if client else None
        self.ids = []
        self.matrix = None
        self.dirty = True
        self._lock = threading.RLock()
        self.last_error = None

    def available(self):
        return bool(self.model)

    def mark_dirty(self):
        self.dirty = True

    def missing_count(self):
        if not self.model:
            return 0
        return len(self.store.missing_embedding_items(self.model))

    def ensure_loaded(self, force=False):
        with self._lock:
            if not force and not self.dirty and self.matrix is not None:
                return
            rows = self.store.load_embeddings(self.model) if self.model else []
            if not rows:
                self.ids = []
                self.matrix = None
                self.dirty = False
                return
            import numpy as np
            vectors = []
            ids = []
            for row in rows:
                vec = np.frombuffer(row['vec'], dtype=np.float32)
                if len(vec) != int(row['dim']):
                    continue
                norm = float(np.linalg.norm(vec))
                vectors.append(vec / norm if norm else vec)
                ids.append(int(row['item_id']))
            self.ids = ids
            self.matrix = np.vstack(vectors).astype(np.float32) if vectors else None
            self.dirty = False

    def build_missing(self, progress=None, batch=8):
        if not self.model:
            return 0
        total = self.missing_count()
        done = 0
        while True:
            rows = self.store.missing_embedding_items(self.model, limit=batch)
            if not rows:
                break
            texts = []
            for row in rows:
                text = '%s\n%s\n%s\n%s' % (
                    row['title'] or '', (row['content'] or '')[:3500],
                    row['tags_text'] or '', row['category_name'] or '')
                texts.append(text)
            try:
                vectors = self.client.embed(texts)
            except Exception as exc:
                self.last_error = str(exc)
                raise
            import numpy as np
            pairs = []
            for row, vec in zip(rows, vectors):
                arr = np.asarray(vec, dtype=np.float32)
                pairs.append((row['id'], len(arr), arr.tobytes()))
            self.store.set_embeddings(self.model, pairs)
            done += len(rows)
            if progress:
                progress(done, total)
            if total and done >= total:
                break
        self.mark_dirty()
        self.ensure_loaded(force=True)
        return done

    def build_async(self, progress=None, done=None):
        def work():
            count = 0
            try:
                count = self.build_missing(progress)
            except Exception as exc:
                self.last_error = str(exc)
            if done:
                done(count, self.last_error)
        threading.Thread(target=work, daemon=True).start()

    def search(self, query, top_k=24):
        self.ensure_loaded()
        if self.matrix is None or not self.ids:
            return []
        import numpy as np
        vec = self.client.embed([query])[0]
        q = np.asarray(vec, dtype=np.float32)
        norm = float(np.linalg.norm(q))
        if norm:
            q = q / norm
        with self._lock:
            scores = self.matrix @ q
        order = scores.argsort()[-max(1, int(top_k)):][::-1]
        return [(self.ids[int(i)], float(scores[int(i)])) for i in order]


def local_retrieve(store, lexical, semantic, ollama, query, top_k=8,
                   category_id=None, tag=None, starred=False, progress=None,
                   hint_context='', rerank_fn=None):
    """词法召回 + bge-m3 语义召回 → 合并 → 模型重排（筛掉不相关 + 排序）。
    rerank_fn 不为空时用它重排（比如分配到云端 API 模型），否则用本地 ollama.rerank。"""
    def say(text):
        if progress:
            progress(text)

    say('词法召回…')
    lexical_hits = lexical.search(query, top_k=24, category_id=category_id,
                                  tag=tag, starred=starred)
    semantic_hits = []
    if semantic is not None and semantic.available():
        try:
            say('语义召回（bge-m3）…')
            semantic_hits = semantic.search(query, top_k=30)
        except Exception as exc:
            say('语义召回失败：%s' % exc)

    grams = query_grams(query)
    rows = {}
    combined = {}
    for hit in lexical_hits:
        rows[hit['id']] = hit
        # 词法分数尺度小、但“唯一命中”会被归一化放大；这里直接用原始分做小幅加成，
        # 让 bge-m3 的语义分做主排序，避免一句“调整心态”压过“睡眠不足”。
        combined[hit['id']] = combined.get(hit['id'], 0.0) + 0.25 * max(0.0, hit['score'])

    for item_id, score in semantic_hits:
        row = store.item(item_id)
        if not row or row['archived']:
            continue
        if category_id and int(row['category_id'] or 0) != int(category_id):
            continue
        if tag and tag.lower() not in (row['tags_text'] or '').lower():
            continue
        if starred and not row['starred']:
            continue
        if item_id not in rows:
            bonus, matched = exact_bonus(row, grams)
            rows[item_id] = {
                'id': item_id, 'title': row['title'], 'content': row['content'],
                'category_id': row['category_id'], 'category_name': row['category_name'],
                'tags_text': row['tags_text'], 'source': row['source'],
                'updated_at': row['updated_at'],
                'created_at': (row['created_at'] if 'created_at' in row.keys()
                               else row['updated_at']),
                'starred': row['starred'], 'score': 0.0, 'cosine': 0.0,
                'bonus': bonus, 'matched': matched[:8],
                'snippet': make_snippet(row['content'], matched or grams),
            }
        combined[item_id] = combined.get(item_id, 0.0) + max(0.0, score)

    if not combined:
        return [], {'reranked': False, 'reason': '', 'lexical': 0, 'semantic': 0}

    # 记忆类型加权：问“怎么做”偏方法、问“什么时候”偏待办……
    wanted_types = guess_question_types(query)
    if wanted_types:
        for item_id in list(combined.keys()):
            item = rows.get(item_id) or {}
            tags = [t.strip() for t in (item.get('tags_text') or '').split(',')
                    if t.strip()]
            if item_memory_type(tags) in wanted_types:
                combined[item_id] = combined.get(item_id, 0.0) * 1.15

    for item_id, score in combined.items():
        if item_id in rows:
            rows[item_id]['score'] = score
    ordered = sorted(rows.values(), key=lambda r: combined.get(r['id'], 0), reverse=True)
    shortlist = ordered[:12]

    meta = {'reranked': False, 'reason': '', 'lexical': len(lexical_hits),
            'semantic': len(semantic_hits), 'error': ''}
    combined_top = max(combined.values()) or 1.0
    final_scores = {item['id']: 0.75 * combined.get(item['id'], 0.0) / combined_top
                    for item in shortlist}
    # 激活扩散：沿 链接 / 同标签 / 同分类 向邻居扩散，把被激活的候选补进 shortlist
    try:
        seeds = {item['id']: combined.get(item['id'], 0.0) / combined_top
                 for item in shortlist}
        extra_nodes = spreading_activation(
            store, seeds, exclude={item['id'] for item in shortlist})
        spread_added = 0
        for node_id, act in extra_nodes[:4]:
            row = store.item(node_id)
            if not row or row['archived']:
                continue
            bonus, matched = exact_bonus(row, grams)
            shortlist.append({
                'id': node_id, 'title': row['title'], 'content': row['content'],
                'category_id': row['category_id'],
                'category_name': row['category_name'],
                'tags_text': row['tags_text'],
                'source': row['source'],
                'updated_at': row['updated_at'],
                'created_at': row['created_at'],
                'starred': row['starred'], 'score': 0.0, 'cosine': 0.0,
                'bonus': bonus, 'matched': matched[:8],
                'snippet': make_snippet(row['content'], matched or grams),
                'via': '激活扩散',
            })
            final_scores[node_id] = 0.75 * max(0.03, min(0.5, float(act)))
            spread_added += 1
        meta['spread'] = spread_added
    except Exception:
        pass
    if (ollama is not None or rerank_fn is not None) and shortlist:
        try:
            say('模型重排（筛掉不相关 + 排序）…')
            original = {number: item for number, item in enumerate(shortlist, 1)}
            total_candidates = len(shortlist)
            reranker = rerank_fn or ollama.rerank
            ranking, reason, drop = reranker(
                query, shortlist, max_candidates=total_candidates,
                context=hint_context)
            meta['reranked'] = True
            meta['reason'] = reason
            drop_set = {number for number in drop
                        if number in original and number not in ranking}
            if drop_set:
                shortlist = [item for number, item in original.items()
                             if number not in drop_set]
                meta['dropped'] = len(drop_set)
            if ranking:
                for position, number in enumerate(ranking):
                    item = original.get(number)
                    if item is None:
                        continue
                    final_scores[item['id']] = (
                        final_scores.get(item['id'], 0.0)
                        + 0.25 * (1.0 - position / max(1, total_candidates - 1)))
                shortlist.sort(key=lambda item: final_scores.get(item['id'], 0.0),
                               reverse=True)
            elif drop_set or (reason and any(k in str(reason)
                              for k in ('不相关', '无关', '没有相关', '都不'))):
                say('模型判断这些候选都不相关，不展示依据')
                shortlist = []
        except Exception as exc:
            meta['error'] = str(exc)
            say('模型重排失败，退回混合排序：%s' % exc)

    results = shortlist[:max(1, int(top_k))]
    top_final = max([final_scores.get(r['id'], 0.0) for r in results] or [1.0]) or 1.0
    for result in results:
        result['relative'] = int(round(final_scores.get(result['id'], 0.0) / top_final * 100))
        result['rank_score'] = final_scores.get(result['id'], 0.0)
    return results, meta


# ------------------------------------------------------------------ 导入
TEXT_SUFFIXES = ('.md', '.markdown', '.txt', '.log', '.text')


def read_text_file(path):
    for encoding in ('utf-8-sig', 'utf-8', 'gbk', 'gb18030'):
        try:
            with open(path, 'r', encoding=encoding) as fh:
                return fh.read()
        except UnicodeDecodeError:
            continue
        except OSError as exc:
            raise RuntimeError('读不了 %s：%s' % (path, exc))
    with open(path, 'r', encoding='utf-8', errors='replace') as fh:
        return fh.read()


def parse_frontmatter(text):
    if not text.startswith('---'):
        return {}, text
    parts = text.split('---', 2)
    if len(parts) < 3:
        return {}, text
    meta = {}
    for line in parts[1].splitlines():
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        value = value.strip()
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            value = value.strip('"\'')
        meta[key.strip()] = value
    return meta, parts[2].lstrip('\n')


def split_text(text, mode='file'):
    text = (text or '').strip()
    if not text:
        return []
    if mode == 'line':
        return [line.strip() for line in text.splitlines() if line.strip()]
    if mode == 'blank':
        return [block.strip() for block in re.split(r'\n\s*\n+', text) if block.strip()]
    return [text]


def import_path(store, path, category=None, mode='file', tags=None):
    category_id = store.category_by_name(category)['id'] if category else None
    files = []
    if os.path.isdir(path):
        for root, _dirs, names in os.walk(path):
            for name in sorted(names):
                if name.lower().endswith(TEXT_SUFFIXES):
                    files.append(os.path.join(root, name))
    elif os.path.isfile(path):
        files.append(path)
    else:
        raise RuntimeError('路径不存在：%s' % path)
    added = skipped = 0
    for file_path in files:
        if file_path.lower().endswith('.desc.txt'):
            continue
        raw = read_text_file(file_path)
        meta, body = parse_frontmatter(raw)
        cat_id = category_id
        if cat_id is None and meta.get('category'):
            cat_id = store.category_by_name(str(meta['category']))['id']
        extra_tags = list(tags or [])
        meta_tags = meta.get('tags')
        if isinstance(meta_tags, str):
            extra_tags += [t.strip() for t in re.split(r'[,，;；]', meta_tags) if t.strip()]
        chunks = split_text(body, mode)
        for chunk in chunks:
            title = derive_title(chunk)
            if meta.get('title') and len(chunks) == 1:
                title = str(meta['title'])
            _item_id, created = store.add_item(title, chunk, cat_id, extra_tags,
                                               source=file_path)
            if created:
                added += 1
            else:
                skipped += 1
    return {'files': len(files), 'added': added, 'skipped': skipped}

# ------------------------------------------------------------------ 视频
VIDEO_SUFFIXES = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv', '.m4v',
                  '.ts', '.wmv', '.mpg', '.mpeg')


def _format_seconds(value):
    try:
        value = max(0, int(value))
    except (TypeError, ValueError):
        value = 0
    return '%02d:%02d' % (value // 60, value % 60)


def _ffmpeg_exe():
    exe = shutil.which('ffmpeg')
    if not exe:
        raise RuntimeError('找不到 ffmpeg。请安装 ffmpeg 并加入 PATH。')
    return exe


def extract_audio(video_path, wav_path):
    cmd = [_ffmpeg_exe(), '-y', '-i', video_path, '-vn', '-ac', '1',
           '-ar', '16000', '-f', 'wav', wav_path]
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          creationflags=CREATE_NO_WINDOW)
    if proc.returncode != 0:
        detail = (proc.stderr or b'').decode('utf-8', 'ignore')[-300:]
        raise RuntimeError('ffmpeg 提取音频失败：%s' % detail)
    return wav_path


def _prepare_cuda_dlls():
    """把 pip 安装的 cuBLAS / cuDNN 目录加入 DLL 搜索路径。"""
    try:
        import sysconfig
        base = sysconfig.get_paths().get('purelib') or ''
    except Exception:
        return
    for name in ('cublas', 'cudnn'):
        folder = os.path.join(base, 'nvidia', name, 'bin')
        if not os.path.isdir(folder):
            continue
        try:
            os.add_dll_directory(folder)
        except (AttributeError, OSError):
            pass
        os.environ['PATH'] = folder + ';' + os.environ.get('PATH', '')


def _gpu_free_mb():
    try:
        out = subprocess.run(
            ['nvidia-smi', '--query-gpu=memory.free', '--format=csv,noheader,nounits'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW, timeout=8).stdout.decode('ascii', 'ignore')
        return int(out.strip().splitlines()[0])
    except Exception:
        return 0


def _whisper_device(progress=None):
    preferred = (os.environ.get('KB_WHISPER_DEVICE') or 'auto').lower()
    if preferred == 'cpu':
        return 'cpu'
    try:
        import ctranslate2
        _prepare_cuda_dlls()
        cuda_types = ctranslate2.get_supported_compute_types('cuda')
    except Exception:
        cuda_types = set()
    if not cuda_types:
        return 'cpu'
    free = _gpu_free_mb()
    need = int(os.environ.get('KB_WHISPER_GPU_MIN_MB', '400'))
    if preferred != 'cuda' and free and free < need:
        if progress:
            progress('显存只剩 %dMB，语音转写改用 CPU' % free)
        return 'cpu'
    if progress:
        progress('语音转写使用 GPU（显存剩余 %dMB）' % free)
    return 'cuda'


def _load_whisper_model(sizes, device=None, progress=None):
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:
        raise RuntimeError('没有安装 faster-whisper（pip install faster-whisper）：%s' % exc)
    device = device or 'cpu'
    compute = 'float16' if device == 'cuda' else 'int8'
    errors = []
    for size in sizes:
        try:
            if progress:
                progress('加载语音模型 %s（%s · 本地缓存）…' % (size, device))
            return WhisperModel(size, device=device, compute_type=compute,
                                local_files_only=True), size
        except Exception:
            continue
    for size in sizes:
        for attempt in range(3):
            try:
                if progress:
                    progress('下载语音模型 %s（第 %d 次）…' % (size, attempt + 1))
                return WhisperModel(size, device=device, compute_type=compute), size
            except Exception as exc:
                text = str(exc)
                if ('429' in text or 'rate limit' in text.lower()) and attempt < 2:
                    wait = 8 * (attempt + 1)
                    if progress:
                        progress('下载被限流，%d 秒后重试…' % wait)
                    time.sleep(wait)
                    continue
                errors.append('%s：%s' % (size, text[:160]))
                break
    raise RuntimeError('加载 Whisper 模型失败。可用 KB_WHISPER_MODEL=tiny 使用已缓存模型，'
                       '或稍后重试。' + '；'.join(errors[-2:]))


def _sub_time(seconds, comma=True):
    try:
        total = int(round(float(seconds) * 1000))
    except (TypeError, ValueError):
        total = 0
    total = max(0, total)
    hours, total = divmod(total, 3600000)
    minutes, total = divmod(total, 60000)
    secs, millis = divmod(total, 1000)
    return '%02d:%02d:%02d%s%03d' % (hours, minutes, secs,
                                     ',' if comma else '.', millis)


def _cue_text(cue, bilingual):
    text = (cue.get('text') or '').strip()
    trans = (cue.get('translation') or '').strip()
    if bilingual and trans and trans != text:
        return text + '\n' + trans
    return text


def cues_to_srt(cues, bilingual=False):
    blocks = []
    index = 0
    for cue in cues:
        body = _cue_text(cue, bilingual)
        if not body:
            continue
        index += 1
        blocks.append('%d\n%s --> %s\n%s\n' % (
            index, _sub_time(cue.get('start', 0), True),
            _sub_time(cue.get('end', 0), True), body))
    return '\n'.join(blocks)


def cues_to_vtt(cues, bilingual=False):
    blocks = ['WEBVTT', '']
    for cue in cues:
        body = _cue_text(cue, bilingual)
        if not body:
            continue
        blocks.append('%s --> %s\n%s\n' % (
            _sub_time(cue.get('start', 0), False),
            _sub_time(cue.get('end', 0), False), body))
    return '\n'.join(blocks)


def export_subtitles(video_path, cues, bilingual=False):
    base = os.path.splitext(os.path.basename(video_path))[0] or '字幕'
    name = base + ('.双语' if bilingual else '')
    srt_text = cues_to_srt(cues, bilingual)
    vtt_text = cues_to_vtt(cues, bilingual)
    folders = [os.path.dirname(os.path.abspath(video_path)),
               os.path.join(HERE, '字幕')]
    last_error = None
    for folder in folders:
        try:
            os.makedirs(folder, exist_ok=True)
            srt_path = os.path.join(folder, name + '.srt')
            vtt_path = os.path.join(folder, name + '.vtt')
            with open(srt_path, 'w', encoding='utf-8-sig', newline='\r\n') as fh:
                fh.write(srt_text)
            with open(vtt_path, 'w', encoding='utf-8', newline='\n') as fh:
                fh.write(vtt_text)
            return srt_path, vtt_path
        except OSError as exc:
            last_error = exc
    raise OSError('字幕文件写不出去：%s' % last_error)


def translate_cues(ollama, cues, target='中文', progress=None, chunk=16,
                   model=None, config=None):
    items = [cue for cue in cues if (cue.get('text') or '').strip()]
    if not items:
        return cues
    total = len(items)
    for start in range(0, total, chunk):
        part = items[start:start + chunk]
        if progress:
            progress('翻译字幕 %d/%d…' % (min(start + chunk, total), total))
        payload = json.dumps([cue['text'] for cue in part], ensure_ascii=False)
        prompt = ('把下面的字幕逐条翻译成%s，保持口语化、简洁。\n'
                  '只输出 JSON 数组，元素是字符串，数量和顺序与输入完全一致；'
                  '不要编号、不要解释、不要输出对象。\n'
                  '示例输入：["Hello.","Good morning."]\n'
                  '示例输出：["你好。","早上好。"]\n'
                  '输入：%s' % (target, payload))
        if config:
            content = api_chat([{'role': 'user', 'content': prompt}],
                               config=config, json_mode=True, temperature=0.1,
                               max_tokens=max(400, 120 * len(part)), timeout=120)
        else:
            content = ollama.chat([{'role': 'user', 'content': prompt}],
                                  json_mode=True, temperature=0.1,
                                  num_predict=max(200, 120 * len(part)),
                                  model=model)
        values = None
        try:
            data = json.loads(content)
        except Exception:
            data = None
        if isinstance(data, list):
            values = [v for v in data if isinstance(v, str)]
        elif isinstance(data, dict):
            strings = [v for v in data.values() if isinstance(v, str)]
            if len(strings) == len(data):
                values = strings
        if not values:
            values = []
            for line in str(content).splitlines():
                line = line.strip()
                if not line or line[:1] in ('{', '[', '"'):
                    continue
                while line and (line[0].isdigit() or line[0] in '[]().,:;、'):
                    line = line[1:]
                line = line.strip().strip('"').strip()
                if line:
                    values.append(line)
        if len(part) == 1 and len(values) > 1:
            values = [' '.join(v.strip() for v in values if v.strip())]
        for i, cue in enumerate(part):
            if i < len(values) and isinstance(values[i], str):
                text = values[i].strip().strip('"').strip()
                if text and text[:1] not in ('{', '['):
                    cue['translation'] = text
    return cues


def _safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|\r\n]+', ' ', name or '').strip()
    name = re.sub(r'\s+', ' ', name)
    return name[:80]


DOWNLOAD_NAME_EXTS = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv', '.m4v', '.wmv', '.mpg', '.mpeg')


def clean_download_base_name(raw):
    """下载文件名（可选）：去路径/非法字符/多打的扩展名；空则返回空串。"""
    text = _safe_filename(str(raw or ''))
    text = re.sub(r'^\[KB\]\s*', '', text, flags=re.I)
    text = re.sub(r'\.(?:%s)$' % '|'.join(e.lstrip('.') for e in DOWNLOAD_NAME_EXTS),
                  '', text, flags=re.I)
    return text.strip(' .')[:80]


def unique_download_base(folder, base):
    """给自定义文件名挑一个不冲突的：已有同名 [KB] 文件就加 (2)、(3)…"""
    base = base or ''
    if not base:
        return ''
    candidate = base
    n = 2
    while any(os.path.isfile(os.path.join(folder, '[KB] ' + candidate + ext))
              for ext in DOWNLOAD_NAME_EXTS):
        candidate = '%s (%d)' % (base, n)
        n += 1
        if n > 999:
            break
    return candidate


def _download_stream(url, path, headers, say, label):
    import requests
    with requests.get(url, headers=headers, timeout=90, stream=True) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get('Content-Length') or 0)
        done = 0
        with open(path, 'wb') as fh:
            for chunk in resp.iter_content(262144):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if total:
                    say('%s %d%%（%.1f/%.1f MB）' % (label, done * 100 // total,
                                                  done / 1048576.0, total / 1048576.0))
                else:
                    say('%s %.1f MB' % (label, done / 1048576.0))


def fetch_article(url, timeout=30):
    """把网页/公众号文章抓成 (标题, 正文)。"""
    import html as _html
    import requests
    headers = {
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                       '(KHTML, like Gecko) Chrome/126.0 Safari/537.36'),
    }
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    html = resp.text or ''
    title = url
    m = re.search(r'<title[^>]*>([\s\S]*?)</title>', html, re.I)
    if m:
        title = _html.unescape(re.sub(r'<[^>]+>', '', m.group(1))).strip() or url
    body = html
    for tag in ('article', 'main'):
        m2 = re.search(r'<%s[^>]*>([\s\S]*?)</%s>' % (tag, tag), html, re.I)
        if m2:
            body = m2.group(1)
            break
    body = re.sub(r'<script[\s\S]*?</script>|<style[\s\S]*?</style>', '\n',
                  body, flags=re.I)
    paras = re.findall(r'<p[^>]*>([\s\S]*?)</p>', body, re.I)
    chunks = []
    for para in paras:
        text = _html.unescape(re.sub(r'<[^>]+>', '', para)).strip()
        if len(text) >= 10:
            chunks.append(text)
    if chunks:
        text = '\n'.join(chunks)
    else:
        text = _html.unescape(re.sub(r'<[^>]+>', '\n', body))
        text = re.sub(r'\n{2,}', '\n', text).strip()
    return title, text


def douyin_download(video_url, folder, progress=None, base_name=None):
    """用无头 Edge 打开抖音页，抓取 DASH 音视频流再合并（绕过签名/登录限制）。"""
    import json as _json
    import urllib.request
    import websocket

    def say(text):
        if progress:
            progress(text)

    resolved = video_url
    location = ''
    try:
        import requests as _requests
        head = _requests.get(
            video_url, allow_redirects=False, timeout=12,
            headers={'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                                    'AppleWebKit/537.36 (KHTML, like Gecko) '
                                    'Chrome/126.0 Safari/537.36')})
        location = head.headers.get('Location') or ''
    except Exception:
        location = ''
    if location:
        resolved = location

    start_url = video_url
    match = re.search(r'(?:video|note)/(\d+)', resolved)
    if match:
        start_url = 'https://www.douyin.com/video/%s' % match.group(1)

    edge = ''
    for cand in (r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                 r'C:\Program Files\Microsoft\Edge\Application\msedge.exe'):
        if os.path.isfile(cand):
            edge = cand
            break
    if not edge:
        raise RuntimeError('没找到 Edge，抖音下载需要 Edge')

    profile = os.path.join(HERE, 'edge_douyin_profile')
    os.makedirs(profile, exist_ok=True)
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()

    profile2 = tempfile.mkdtemp(prefix='kbdy_prof_')
    say('打开抖音页面…')
    proc = None
    pages = []
    for use_profile in (profile, profile2):
        for lock in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
            try:
                lock_path = os.path.join(use_profile, lock)
                if os.path.exists(lock_path):
                    os.remove(lock_path)
            except Exception:
                pass
        sock2 = socket.socket()
        sock2.bind(('127.0.0.1', 0))
        port = sock2.getsockname()[1]
        sock2.close()
        proc = subprocess.Popen(
            [edge, '--headless=new', '--disable-gpu', '--mute-audio',
             '--remote-debugging-port=%d' % port, '--user-data-dir=' + use_profile,
             '--no-first-run', '--no-default-browser-check',
             '--disable-features=AppBoundEncryption,msEdgeAppBoundEncryption', start_url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW)
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1)
            try:
                with urllib.request.urlopen('http://127.0.0.1:%d/json' % port, timeout=2) as resp:
                    targets = _json.load(resp)
                pages = [t for t in targets if t.get('type') == 'page']
                if pages:
                    break
            except Exception:
                continue
        if pages:
            break
        try:
            subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
        time.sleep(2)
    if not pages:
        shutil.rmtree(profile2, ignore_errors=True)
        raise RuntimeError('抖音页面没打开（Edge 启动失败）')

    ws = None
    try:

        ws = websocket.create_connection(pages[0]['webSocketDebuggerUrl'], timeout=15)
        counter = [0]

        def send(method, params=None):
            counter[0] += 1
            mid = counter[0]
            ws.send(_json.dumps({'id': mid, 'method': method, 'params': params or {}}))
            while True:
                msg = _json.loads(ws.recv())
                if msg.get('id') == mid:
                    return msg

        send('Runtime.enable')
        send('Network.enable')
        ready = False
        for _ in range(25):
            time.sleep(1)
            probe = send('Runtime.evaluate', {'expression': 'document.title', 'returnByValue': True})
            page_title = probe.get('result', {}).get('result', {}).get('value') or ''
            body = send('Runtime.evaluate', {
                'expression': '(document.body.innerText||"").slice(0,300)',
                'returnByValue': True})
            body_text = body.get('result', {}).get('result', {}).get('value') or ''
            if '验证码' in page_title or '验证码' in body_text or '滑块' in body_text:
                raise RuntimeError('抖音要求安全验证，请等 10 分钟左右再试')
            count = send('Runtime.evaluate', {
                'expression': 'document.querySelectorAll("video").length',
                'returnByValue': True})
            if (count.get('result', {}).get('result', {}).get('value') or 0) > 0:
                ready = True
                break
        if not ready:
            raise RuntimeError('抖音页面没有加载出播放器，稍后重试')
        send('Runtime.evaluate', {
            'expression': 'var v=document.querySelector("video"); if(v){v.muted=true;v.play();}',
            'returnByValue': True})

        say('抓取播放地址…')
        video = ''
        audio = ''
        started = time.time()
        deadline = started + 45
        while time.time() < deadline and not (video and audio):
            if video and time.time() - started > 12:
                break
            try:
                ws.settimeout(1.0)
                msg = _json.loads(ws.recv())
            except Exception:
                continue
            if msg.get('method') == 'Network.responseReceived':
                resp = msg['params']['response']
                u = resp.get('url') or ''
                mime = (resp.get('mimeType') or '').lower()
                if ('douyinvod' in u or '.mp4' in u) and not u.startswith('data:'):
                    if ('audio' in mime or 'media-audio' in u) and not audio:
                        audio = u
                    elif ('video' in mime or 'media-video' in u) and not video:
                        video = u
        title = ''
        try:
            res = send('Runtime.evaluate', {'expression': 'document.title', 'returnByValue': True})
            title = (res.get('result', {}).get('result', {}).get('value') or '').strip()
        except Exception:
            pass
        desc = ''
        try:
            meta = send('Runtime.evaluate', {
                'expression': '(document.querySelector("meta[name=description]")||{}).content||""',
                'returnByValue': True})
            desc = (meta.get('result', {}).get('result', {}).get('value') or '').strip()
        except Exception:
            desc = ''
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        try:
            subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
        shutil.rmtree(profile2, ignore_errors=True)

    if not video:
        if title or desc:
            raise RuntimeError('抖音图文：%s\n%s' % ((title or '')[:80],
                                                  (desc or '')[:1500]))
        raise RuntimeError('没抓到视频流：链接可能已失效，或作品是图文/需要验证。请在抖音里重新复制分享链接再试')

    explicit_name = bool(str(base_name or '').strip())
    plain_name = _safe_filename(base_name or title) or '抖音视频'
    name = '[KB] ' + plain_name
    out_path = os.path.join(folder, name + '.mp4')
    plain_path = os.path.join(folder, plain_name + '.mp4')
    if not explicit_name:
        for cand in (out_path, plain_path):
            if os.path.isfile(cand) and os.path.getsize(cand) > 1024:
                say('本地已有同名视频，跳过下载')
                return title or plain_name, cand

    headers = {
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                       '(KHTML, like Gecko) Chrome/126.0 Safari/537.36'),
        'Referer': 'https://www.douyin.com/',
    }
    workdir = tempfile.mkdtemp(prefix='kbdy_')
    try:
        vpath = os.path.join(workdir, 'v.mp4')
        _download_stream(video, vpath, headers, say, '视频')
        if audio:
            apath = os.path.join(workdir, 'a.m4a')
            _download_stream(audio, apath, headers, say, '音频')
            say('合并音视频…')
            result = subprocess.run(
                [_ffmpeg_exe(), '-y', '-loglevel', 'error', '-i', vpath, '-i', apath,
                 '-c', 'copy', out_path],
                capture_output=True, creationflags=CREATE_NO_WINDOW)
            if result.returncode != 0 or not os.path.isfile(out_path):
                raise RuntimeError('ffmpeg 合并失败')
        else:
            shutil.copy2(vpath, out_path)
        if desc:
            try:
                with open(os.path.splitext(out_path)[0] + '.desc.txt',
                          'w', encoding='utf-8') as fh:
                    fh.write(desc[:4000])
            except OSError:
                pass
        return title or name, out_path
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _run_transcribe(model, wav_path, progress=None):
    segments, info = model.transcribe(wav_path, vad_filter=True, beam_size=1)
    lines = []
    cues = []
    for segment in segments:
        text = (segment.text or '').strip()
        if not text:
            continue
        start = float(getattr(segment, 'start', 0) or 0)
        end = float(getattr(segment, 'end', start) or start)
        lines.append('[%s] %s' % (_format_seconds(start), text))
        cues.append({'start': start, 'end': end, 'text': text})
        if progress:
            progress('转写中 %s' % _format_seconds(end))
    return '\n'.join(lines), getattr(info, 'language', '') or '', cues


def transcribe_audio(wav_path, progress=None, model_size=None):
    os.environ.setdefault('HF_ENDPOINT', 'https://hf-mirror.com')
    configured = (str(model_size or '').strip()
                  or os.environ.get('KB_WHISPER_MODEL')
                  or str(load_settings().get('whisper_model') or '')).strip()
    sizes = [configured] if configured else ['small', 'base', 'tiny']
    device = _whisper_device(progress)
    model, used = _load_whisper_model(sizes, device, progress)
    if progress and used != sizes[0]:
        progress('语音模型：%s（%s 不可用，已回退）' % (used, sizes[0]))
    try:
        return _run_transcribe(model, wav_path, progress)
    except Exception as exc:
        if device != 'cuda':
            raise
        if progress:
            progress('GPU 转写失败（%s），改用 CPU 重试…' % str(exc)[:100])
        model, used = _load_whisper_model(sizes, 'cpu', progress)
        return _run_transcribe(model, wav_path, progress)


def sample_video_frames(video_path, max_frames=4):
    import base64
    import cv2
    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        return []
    total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if total <= 0:
        capture.release()
        return []
    frames = []
    for index in range(max_frames):
        target = int(total * (index + 0.5) / max_frames)
        capture.set(cv2.CAP_PROP_POS_FRAMES, target)
        ok, frame = capture.read()
        if not ok:
            continue
        height, width = frame.shape[:2]
        if width > 512:
            frame = cv2.resize(frame, (512, int(height * 512 / width)))
        ok, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if ok:
            frames.append(base64.b64encode(buffer.tobytes()).decode('ascii'))
    capture.release()
    return frames


def describe_video_frames(ollama, frames, progress=None, model=None):
    if not frames:
        return ''
    model = (str(model or '').strip()
             or os.environ.get('KB_VISION_MODEL')
             or str(load_settings().get('vision_model') or '')
             or 'qwen3-vl:8b-instruct').strip()
    if progress:
        progress('画面分析中（%s）…' % model)
    messages = [{
        'role': 'user',
        'content': '这些是从同一个视频里等间隔抽取的画面。请用中文概括：场景、人物/物体、'
                   '画面中的文字（字幕、标题、图表、标语，尽量完整抄下来）、发生的变化。只依据画面，不要编造。',
        'images': frames,
    }]
    return ollama.chat(messages, num_predict=500, timeout=180, model=model,
                       num_ctx=6144)


def api_chat(messages, config=None, json_mode=False, temperature=0.1,
             max_tokens=2000, timeout=180):
    import requests
    config = config or ai_config()
    if not config:
        raise RuntimeError('没有配置云端 API Key')
    payload = {
        'model': config['model'],
        'messages': messages,
        'temperature': float(temperature),
        'max_tokens': int(max_tokens),
        'stream': False,
    }
    if json_mode:
        payload['response_format'] = {'type': 'json_object'}
    resp = requests.post(config['base'] + '/chat/completions',
                         headers={'Authorization': 'Bearer ' + config['key'],
                                  'Content-Type': 'application/json'},
                         json=payload, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError('API HTTP %s：%s' % (resp.status_code,
                                              (resp.text or '')[:300]))
    data = resp.json()
    try:
        return data['choices'][0]['message']['content'].strip()
    except (KeyError, IndexError, TypeError):
        raise RuntimeError('API 返回格式看不懂：%s' % str(data)[:300])


def api_vision_describe(config, frames, model, progress=None, timeout=120):
    if not frames:
        return ''
    model = str(model or (config or {}).get('model') or '').strip()
    config = api_config_with_model(config, model)
    if progress:
        progress('画面分析（云端 API · %s）…' % model)
    content = [{
        'type': 'text',
        'text': ('这些是从同一个视频里等间隔抽取的画面。请用中文概括：场景、人物/物体、'
                 '发生的变化；并把画面里出现的所有文字（字幕、标题、图表、标语）'
                 '尽量完整抄下来。只依据画面，不要编造。'),
    }]
    for b64 in frames:
        content.append({'type': 'image_url',
                        'image_url': {'url': 'data:image/jpeg;base64,' + b64}})
    return api_chat([{'role': 'user', 'content': content}], config=config,
                    temperature=0.1, max_tokens=800, timeout=timeout)


def image_note_data(ollama, image_path, progress=None):
    import base64
    mime = 'image/jpeg'
    try:
        from PIL import Image as _Image
        import io as _io
        img = _Image.open(image_path)
        img.load()
        w, h = img.size
        if max(w, h) > 1600:
            scale = 1600.0 / max(w, h)
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')
        buf = _io.BytesIO()
        img.save(buf, format='JPEG', quality=88)
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
    except Exception:
        with open(image_path, 'rb') as fh:
            b64 = base64.b64encode(fh.read()).decode('ascii')
        if not image_path.lower().endswith(('.jpg', '.jpeg')):
            mime = 'image/png'
    prompt = ('今天是 %s。这是一张图片（可能是通知、课程安排、聊天记录或截图）。\n'
              '任务不是照抄文字，而是把图里的有效信息整理成一条条可独立记录的事项。\n'
              '要求：\n'
              '1. events：图里有几件独立的事就列几条，最多 20 条；同一个事项的多条要点'
              '必须放在同一条的 points 里，不要一行要点就拆成一条；只有事项不同、'
              '或同一事项有不同截止时间时才拆开。每条包含：\n'
              '   - title：不超过 20 字；\n'
              '   - points：2-4 行要点，每行以「· 」开头，只写这条事项的关键信息；\n'
              '   - deadline：这条事需要行动的时间，格式 YYYY-MM-DD 或 YYYY-MM-DD HH:MM'
              '（图里写了具体钟点如 9:30 就带上；相对时间按今天换算）；没有就留空字符串。\n'
              '   图片里没有的信息不要编造；人名、数字、日期、邮箱、文件名必须与图片一致。\n'
              '2. summary：用一句话概括整张图，不超过 40 字。\n'
              '3. reminder：所有事项里最早的截止日期，没有就留空。\n'
              '4. 如果图片没有值得记录的内容（纯广告、无意义截图），events 输出空数组，'
              'summary 写「无明显有效信息」。\n'
              '只输出 JSON：{"events":[{"title":"...","points":"...",'
              '"deadline":"YYYY-MM-DD 或 空"}],"summary":"...",'
              '"reminder":"YYYY-MM-DD 或 空字符串"}'
              % local_today())
    settings = load_settings()
    kind, chosen = task_model(settings, 'image_note')
    api_vis = str(settings.get('api_vision_model') or '').strip()
    if kind == 'api' and chosen:
        cfg = api_config_with_model(ai_config(settings), chosen)
        if not cfg:
            raise RuntimeError('「随手记图片识别」选了云端 API（%s），但还没配置 API Key，'
                               '请先点「API 设置」填好。' % chosen)
    elif kind == 'local' and chosen:
        cfg = None
    else:
        cfg = ai_config(settings) if (api_vis and settings.get('video_vision_api')) else None
    if cfg:
        if progress:
            progress('识别图片（云端 API · %s）…' % cfg.get('model', ''))
        content = api_chat([{'role': 'user', 'content': [
            {'type': 'text', 'text': prompt},
            {'type': 'image_url',
             'image_url': {'url': 'data:%s;base64,' % mime + b64}}]}],
            config=cfg, json_mode=True, max_tokens=2200, timeout=120)
    else:
        if kind == 'local' and chosen:
            model = chosen
        else:
            model = str(settings.get('vision_model') or 'qwen3-vl:8b-instruct')
        if progress:
            progress('识别图片（本地 %s）…' % model)
        content = ollama.chat([{'role': 'user', 'content': prompt,
                                'images': [b64]}],
                              json_mode=True, num_predict=2200, timeout=240,
                              model=model, num_ctx=4096)
    return load_json_from_text(content)


def image_note_events(data):
    parsed = []
    for item in (data or {}).get('events') or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '').strip()[:60]
        points = str(item.get('points') or item.get('summary') or '').strip()
        deadline = str(item.get('deadline') or '').strip()
        if deadline:
            try:
                deadline = validate_reminder(deadline)
            except ValueError:
                deadline = ''
        if not (title or points):
            continue
        parsed.append({'title': title or points[:20], 'points': points,
                       'deadline': deadline})
        if len(parsed) >= 40:
            break

    merged = {}
    order = []
    for ev in parsed:
        key = (ev['title'], ev['deadline'])
        if key in merged:
            extra = ev['points'].strip()
            if extra and extra not in merged[key]['points']:
                merged[key]['points'] = (merged[key]['points'] + '\n' + extra).strip()
        else:
            merged[key] = dict(ev)
            order.append(key)
    return [merged[key] for key in order][:20]


def image_note_text(data):
    """单条笔记正文：多事项时逐条列出（带截止日期），单事项直接给要点。"""
    data = data or {}
    events = image_note_events(data)
    if not events:
        return str(data.get('summary') or data.get('text') or '').strip()
    if len(events) == 1:
        ev = events[0]
        return ev['points'] or ev['title']
    parts = []
    for index, ev in enumerate(events, 1):
        head = ev['title']
        if ev['deadline']:
            head += '（截止 %s）' % ev['deadline']
        parts.append('【%d】%s\n%s' % (
            index, head, ev['points'] or '· ' + ev['title']))
    return '\n\n'.join(parts)


BOOK_SUFFIXES = ('.pdf', '.txt', '.md', '.epub')


def extract_book_text(path):
    """读取一本书的纯文本，返回 (标题, 正文)。支持 PDF / TXT / MD / EPUB。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == '.pdf':
        from pypdf import PdfReader
        reader = PdfReader(path)
        pages = []
        for page in reader.pages:
            try:
                pages.append(page.extract_text() or '')
            except Exception:
                continue
        text = '\n'.join(pages)
        title = ''
        try:
            meta = reader.metadata
            if meta and meta.title:
                title = str(meta.title).strip()
        except Exception:
            title = ''
        title = title or os.path.splitext(os.path.basename(path))[0]
    elif ext == '.epub':
        import zipfile
        import html as _html
        parts = []
        with zipfile.ZipFile(path) as zf:
            for name in sorted(zf.namelist()):
                if not name.lower().endswith(('.xhtml', '.html', '.htm')):
                    continue
                raw = zf.read(name).decode('utf-8', 'ignore')
                raw = re.sub(r'(?is)<(script|style).*?</\1>', ' ', raw)
                raw = re.sub(r'(?s)<[^>]+>', '\n', raw)
                parts.append(_html.unescape(raw))
        text = '\n'.join(parts)
        title = os.path.splitext(os.path.basename(path))[0]
    else:
        raw = read_text_file(path)
        _meta, text = parse_frontmatter(raw)
        title = os.path.splitext(os.path.basename(path))[0]
    text = re.sub(r'[ \t]+', ' ', text or '')
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    return title, text


CHAPTER_RE = re.compile(
    r'^(第\s*[一二三四五六七八九十百千零两\d]+\s*[章节篇回卷]|Chapter\s+\d+|CHAPTER\s+\d+)')


def split_book_chunks(text, size=2200):
    """按段落把书切成 ~size 字的块，返回 [(章节名, 内容)]。"""
    chunks = []
    chapter = ''
    buffer = []
    length = 0
    for line in (text or '').splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if len(stripped) <= 40 and CHAPTER_RE.match(stripped):
            chapter = stripped
        if len(stripped) > size * 2:
            for start in range(0, len(stripped), size):
                chunks.append((chapter, stripped[start:start + size]))
            continue
        if buffer and length + len(stripped) + 1 > size:
            chunks.append((chapter, '\n'.join(buffer)))
            buffer = []
            length = 0
        buffer.append(stripped)
        length += len(stripped) + 1
    if buffer:
        chunks.append((chapter, '\n'.join(buffer)))
    return chunks


def _book_points_prompt(book_title, chapter, chunk, names, max_points):
    return (
        '下面是《%s》中的一段内容%s。请提取可独立检索的知识点。\n'
        '要求：\n'
        '1. 每条包含：title（不超过 20 字）、content（2-5 句，脱离原文也能看懂）、'
        'category（只能从：%s 中选）、tags（1-3 个短标签）。\n'
        '2. 只保留有信息量的观点、方法、事实、案例；去掉过渡句、客套话、目录和重复内容。\n'
        '3. 用简体中文输出；最多 %d 条；宁少勿滥。\n'
        '只输出 JSON：{"points":[{"title":"...","content":"...","category":"...","tags":["..."]}]}\n\n'
        '内容：\n%s'
        % (book_title, ('（%s）' % chapter) if chapter else '',
           '、'.join(names) or '其他', max_points, chunk[:2600])
    )


def extract_book_points(ollama, config, book_title, chapter, chunk, categories,
                        max_points=6, model=None):
    names = [name for name in categories if name]
    prompt = _book_points_prompt(book_title, chapter, chunk, names, max_points)
    if config:
        text = api_chat([{'role': 'user', 'content': prompt}], config=config,
                        json_mode=True, temperature=0.1, max_tokens=1800,
                        timeout=180)
    else:
        text = ollama.chat([{'role': 'user', 'content': prompt}],
                           json_mode=True, num_predict=1800, timeout=240,
                           model=model)
    data = load_json_from_text(text)
    points = []
    for item in (data.get('points') or []):
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '').strip()[:80]
        content = str(item.get('content') or '').strip()
        if not content or len(content) < 8:
            continue
        category = str(item.get('category') or '').strip()
        tags = []
        for tag in (item.get('tags') or []):
            tag = str(tag).strip()
            if tag and tag not in tags:
                tags.append(tag[:20])
        points.append({'title': title or content[:20], 'content': content,
                       'category': category, 'tags': tags[:4]})
        if len(points) >= max_points:
            break
    return points


def book_state_path():
    return os.path.join(HERE, '已蒸馏书籍.json')


def load_book_state():
    try:
        with open(book_state_path(), encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_book_state(data):
    try:
        with open(book_state_path(), 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass


def _video_points_prompt(names, transcript, vision_text, description, max_points):
    return (
        '下面是一段视频的语音转写（可能还有画面摘要）。请把它拆成可独立检索的知识点。\n'
        '要求：\n'
        '1. 每条知识点包含：title（不超过 20 字）、content（保留关键细节，2-5 句，'
        '脱离视频也能看懂）、category（只能从：%s 中选）、tags（1-3 个短标签）。\n'
        '2. 去掉寒暄、口头禅、重复内容和纯广告。用简体中文输出。\n'
        '3. 每条的第一个 tag 必须是内容类型：故事 / 方法 / 工具 / 观点 之一。\n'
        '4. 最多 %d 条；宁少勿滥。\n'
        '只输出 JSON：{"points":[{"title":"...","content":"...","category":"...",'
        '"tags":["..."]}]}\n\n'
        '语音转写：\n%s\n\n画面摘要：\n%s\n\n视频简介/文案：\n%s'
        % ('、'.join(names) or '其他', max_points,
           ((transcript or '').strip() or '（无语音内容）')[:6000],
           (vision_text or '')[:1500],
           (description or '（无）')[:1500])
    )


def extract_video_points_api(config, transcript, vision_text, categories,
                             max_points=10, progress=None, description=''):
    if not ((transcript or '').strip() or (vision_text or '').strip()):
        return []
    names = [name for name in categories if name]
    if progress:
        progress('提取知识点（云端 API · %s）…' % (config or {}).get('model', ''))
    text = api_chat([{'role': 'user',
                      'content': _video_points_prompt(names, transcript,
                                                      vision_text, description,
                                                      max_points)}],
                    config=config, json_mode=True, temperature=0.1,
                    max_tokens=2000, timeout=180)
    data = load_json_from_text(text)
    points = []
    for item in (data.get('points') or []):
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '').strip()[:80]
        content = str(item.get('content') or '').strip()
        if not content or len(content) < 8:
            continue
        category = str(item.get('category') or '').strip()
        tags = []
        for tag in (item.get('tags') or []):
            tag = str(tag).strip()
            if tag and tag not in tags:
                tags.append(tag[:20])
        points.append({'title': title or content[:20], 'content': content,
                       'category': category, 'tags': tags[:4]})
        if len(points) >= max_points:
            break
    return points


def extract_video_points(ollama, transcript, vision_text, categories,
                         max_points=10, progress=None, model=None, description=''):
    if not ((transcript or '').strip() or (vision_text or '').strip()):
        return []
    names = [name for name in categories if name]
    prompt = (
        '下面是一段视频的语音转写（可能还有画面摘要）。请把它拆成可独立检索的知识点。\n'
        '要求：\n'
        '1. 每条知识点包含：title（不超过 20 字）、content（保留关键细节，2-5 句，'
        '脱离视频也能看懂）、category（只能从：%s 中选）、tags（1-3 个短标签）。\n'
        '2. 去掉寒暄、口头禅、重复内容和纯广告。用简体中文输出。\n'
        '3. 每条的第一个 tag 必须是内容类型：故事 / 方法 / 工具 / 观点 之一。\n'
        '4. 最多 %d 条；宁少勿滥。\n'
        '只输出 JSON：{"points":[{"title":"...","content":"...","category":"...",'
        '"tags":["..."]}]}\n\n'
        '语音转写：\n%s\n\n画面摘要：\n%s\n\n视频简介/文案：\n%s'
        % ('、'.join(names) or '其他', max_points,
           ((transcript or '').strip() or '（无语音内容）')[:6000],
           (vision_text or '')[:1500],
           (description or '（无）')[:1500])
    )
    if progress:
        progress('提取知识点…')
    text = ollama.chat([{'role': 'user', 'content': prompt}],
                       json_mode=True, num_predict=1600, timeout=600,
                       model=model)
    data = load_json_from_text(text)
    points = []
    for item in (data.get('points') or []):
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '').strip()[:80]
        content = str(item.get('content') or '').strip()
        if not content or len(content) < 8:
            continue
        category = str(item.get('category') or '').strip()
        tags = []
        for tag in (item.get('tags') or []):
            tag = str(tag).strip()
            if tag and tag not in tags:
                tags.append(tag[:20])
        points.append({'title': title or content[:20], 'content': content,
                       'category': category, 'tags': tags[:4]})
        if len(points) >= max_points:
            break
    return points


VIDEO_TITLE_EXTS = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv',
                    '.m4v', '.wmv', '.mpg', '.mpeg')


def norm_video_title(text):
    """视频标题归一化：去 [KB] 前缀、- 抖音 后缀、标点空格表情，转小写。"""
    text = (text or '').strip()
    text = re.sub(r'^\[KB\]\s*', '', text)
    text = re.sub(r'\s*[-–—]\s*抖音\s*$', '', text)
    text = re.sub(r'[\s\W_]+', '', text, flags=re.UNICODE).lower()
    return text


def known_video_titles(store):
    """仓库里已导入过的视频标题（归一化）：来自条目来源、已分析链接、已下载、已同步收藏。"""
    keys = set()

    def add(text):
        key = norm_video_title(text)
        if len(key) >= 8:
            keys.add(key)

    try:
        for row in store.conn.execute(
                "SELECT DISTINCT source FROM items WHERE source != ''"):
            src = row[0] or ''
            if src.lower().endswith(VIDEO_TITLE_EXTS):
                add(os.path.splitext(os.path.basename(src))[0])
    except Exception:
        pass
    for name in ('已分析链接.json', '已下载.json'):
        try:
            with open(os.path.join(HERE, name), 'r', encoding='utf-8') as fh:
                data = json.load(fh)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if name == '已分析链接.json':
            for file_name in data:
                if str(file_name).lower().endswith(VIDEO_TITLE_EXTS):
                    add(os.path.splitext(str(file_name))[0])
        else:
            for info in data.values():
                path = (info or {}).get('path') or ''
                if path.lower().endswith(VIDEO_TITLE_EXTS):
                    add(os.path.splitext(os.path.basename(path))[0])
    try:
        with open(os.path.join(HERE, '已同步收藏.json'), 'r', encoding='utf-8') as fh:
            seen = json.load(fh)
        for value in (seen or {}).values():
            if isinstance(value, str) and value.lower().endswith(VIDEO_TITLE_EXTS):
                add(os.path.splitext(os.path.basename(value))[0])
    except Exception:
        pass
    return keys


def video_title_known(title, known_keys):
    key = norm_video_title(title)
    if len(key) < 8:
        return False
    probe = key[:24]
    for known in known_keys:
        if known == key:
            return True
        if known.startswith(probe) or key.startswith(known[:24]):
            return True
    return False


def video_cache_dir(video_path):
    """单个视频的断点目录：D:\\知识仓库\\视频缓存\\<hash>。"""
    key = hashlib.sha1(
        os.path.normcase(os.path.abspath(video_path)).encode('utf-8')).hexdigest()[:16]
    return os.path.join(HERE, '视频缓存', key)


def _cache_read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return None


def _cache_write_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def video_has_checkpoint(video_path):
    return _cache_read_json(
        os.path.join(video_cache_dir(video_path), 'info.json')) is not None


def analyze_video(store, ollama, video_path, with_vision=True, progress=None,
                  whisper_model=None, vision_model=None,
                  split_points=True, keep_raw=False,
                  export_subs=False, bilingual=False, sub_target='中文'):
    def say(text):
        if progress:
            progress(text)

    title = os.path.splitext(os.path.basename(video_path))[0] or '视频'
    cache_dir = video_cache_dir(video_path)
    try:
        stat = os.stat(video_path)
    except OSError:
        stat = None
    cached_info = _cache_read_json(os.path.join(cache_dir, 'info.json')) or {}
    same_file = bool(
        stat and cached_info.get('path') == os.path.abspath(video_path)
        and cached_info.get('size') == stat.st_size
        and abs(float(cached_info.get('mtime') or 0) - stat.st_mtime) < 1.0)
    if not same_file:
        shutil.rmtree(cache_dir, ignore_errors=True)
        cached_info = {'path': os.path.abspath(video_path),
                       'size': stat.st_size if stat else 0,
                       'mtime': stat.st_mtime if stat else 0}
        _cache_write_json(os.path.join(cache_dir, 'info.json'), cached_info)
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except Exception:
        pass
    _video_settings = load_settings()
    _w_kind, _w_model = task_model(_video_settings, 'whisper')
    if _w_kind == 'whisper' and _w_model:
        whisper_model = _w_model
    whisper_key = str(whisper_model
                      or os.environ.get('KB_WHISPER_MODEL')
                      or _video_settings.get('whisper_model') or '')
    transcript = ''
    language = ''
    cues = []
    tr_cached = _cache_read_json(os.path.join(cache_dir, 'transcript.json'))
    if (isinstance(tr_cached, dict) and tr_cached.get('whisper_model') == whisper_key
            and isinstance(tr_cached.get('cues'), list)):
        transcript = tr_cached.get('transcript') or ''
        language = tr_cached.get('language') or ''
        cues = tr_cached.get('cues') or []
        if tr_cached.get('no_audio'):
            say('已从断点继续：这条视频没有音轨，跳过语音转写')
        else:
            say('已从断点继续：跳过语音转写')
    else:
        no_audio = False
        workdir = tempfile.mkdtemp(prefix='kbvideo_')
        wav_path = os.path.join(workdir, 'audio.wav')
        try:
            say('提取音频…')
            try:
                extract_audio(video_path, wav_path)
            except Exception as audio_exc:
                no_audio = True
                say('没有可用音轨，跳过语音转写，只做画面分析（%s）'
                    % str(audio_exc)[:40])
            if not no_audio:
                say('语音转写…')
                transcript, language, cues = transcribe_audio(
                    wav_path, progress=progress, model_size=whisper_model)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        _cache_write_json(os.path.join(cache_dir, 'transcript.json'),
                          {'whisper_model': whisper_key, 'no_audio': no_audio,
                           'transcript': transcript,
                           'language': language, 'cues': cues})

    description = ''
    try:
        desc_path = os.path.splitext(os.path.abspath(video_path))[0] + '.desc.txt'
        if os.path.isfile(desc_path):
            with open(desc_path, 'r', encoding='utf-8') as fh:
                description = fh.read().strip()[:2000]
    except Exception:
        description = ''

    subtitle_paths = []
    subtitle_error = ''
    if export_subs and cues:
        if bilingual:
            trans_cache = os.path.join(
                cache_dir, 'cues_%s.json' % re.sub(r'[^\w.-]', '_', sub_target))
            saved_cues = _cache_read_json(trans_cache)
            if isinstance(saved_cues, list) and len(saved_cues) == len(cues):
                cues = saved_cues
                say('已从断点继续：跳过字幕翻译')
            else:
                try:
                    _sub = load_settings()
                    _sub_kind, _sub_model = task_model(_sub, 'subtitle')
                    _sub_cfg = None
                    _sub_local = None
                    if _sub_kind == 'local' and _sub_model:
                        _sub_local = _sub_model
                    elif _sub_kind == 'api' and _sub_model:
                        _sub_cfg = api_config_with_model(ai_config(_sub), _sub_model)
                    say('翻译字幕（%s · %s）…' % (
                        sub_target, _sub_model if (_sub_cfg or _sub_local) else '默认模型'))
                    cues = translate_cues(ollama, cues, target=sub_target,
                                          progress=progress, model=_sub_local,
                                          config=_sub_cfg) or cues
                    _cache_write_json(trans_cache, cues)
                except Exception as exc:
                    subtitle_error = '翻译失败：%s' % str(exc)[:120]
                    if progress:
                        progress(subtitle_error)
        try:
            say('导出字幕…')
            subtitle_paths = list(export_subtitles(video_path, cues,
                                                    bilingual=bilingual))
        except Exception as exc:
            subtitle_error = ('%s；%s' % (subtitle_error, exc)
                              if subtitle_error else str(exc))
            if progress:
                progress('字幕导出失败：%s' % str(exc)[:80])

    vision_text = ''
    if with_vision:
        _vs = load_settings()
        _v_kind, _v_model = task_model(_vs, 'vision')
        if _v_kind == 'local' and _v_model:
            vision_model = _v_model
            api_vis = ''
            use_api_vis = False
        elif _v_kind == 'api' and _v_model:
            api_vis = _v_model
            use_api_vis = True
        else:
            api_vis = str(_vs.get('api_vision_model') or '').strip()
            use_api_vis = bool(_vs.get('video_vision_api', False))
        eff_vision_model = str(
            vision_model or _vs.get('vision_model') or '')
        vis_key = '%s|%s|%s' % (eff_vision_model, api_vis, str(use_api_vis))
        vis_cached = _cache_read_json(os.path.join(cache_dir, 'vision.json'))
        if isinstance(vis_cached, dict) and vis_cached.get('key') == vis_key:
            vision_text = vis_cached.get('text') or ''
            say('已从断点继续：跳过画面分析')
        else:
            frames = []
            vision_text_api = ''
            try:
                say('抽取画面…')
                frames = sample_video_frames(video_path)
                cfg_vis = None
                if api_vis and use_api_vis:
                    cfg_vis = api_config_with_model(ai_config(_vs), api_vis)
                if cfg_vis:
                    try:
                        vision_text_api = api_vision_describe(
                            cfg_vis, frames, api_vis, progress=progress)
                    except Exception as exc:
                        if progress:
                            progress('API 画面分析失败（%s），改用本地…' % str(exc)[:60])
            except Exception:
                frames = []
            try:
                if vision_text_api:
                    vision_text = vision_text_api
                else:
                    vision_text = describe_video_frames(ollama, frames,
                                                        progress=progress,
                                                        model=vision_model)
            except Exception as exc:
                retry_model = 'qwen3-vl:8b-instruct'
                try:
                    if not frames or (vision_model or '') == retry_model:
                        raise
                    if progress:
                        progress('画面分析失败，改用 %s 重试…' % retry_model)
                    vision_text = describe_video_frames(ollama, frames,
                                                        progress=progress,
                                                        model=retry_model)
                except Exception:
                    vision_text = '（画面分析失败：%s）' % exc
            if vision_text and not vision_text.startswith('（画面分析失败'):
                _cache_write_json(os.path.join(cache_dir, 'vision.json'),
                                  {'key': vis_key, 'text': vision_text})

    usable_vision = (vision_text or '').strip()
    if usable_vision.startswith('（画面分析失败'):
        usable_vision = ''
    has_source = bool((transcript or '').strip() or usable_vision)
    points = []
    extract_error = ''
    pts_sig = hashlib.sha1(
        ('%s|%s|%s|%s' % (
            hashlib.sha1((transcript or '').encode('utf-8')).hexdigest(),
            hashlib.sha1((vision_text or '').encode('utf-8')).hexdigest(),
            hashlib.sha1((description or '').encode('utf-8')).hexdigest(),
            'split' if split_points else 'raw')).encode('utf-8')).hexdigest()
    pts_meta = _cache_read_json(os.path.join(cache_dir, 'points.json'))
    if (split_points and has_source and isinstance(pts_meta, dict)
            and pts_meta.get('sig') == pts_sig
            and isinstance(pts_meta.get('points'), list)):
        points = pts_meta.get('points') or []
        say('已从断点继续：跳过知识点提取')
    elif split_points and has_source:
        names = [row['name'] for row in store.categories()]
        _ps = load_settings()
        _p_kind, _p_model = task_model(_ps, 'video_points')
        cfg = None
        video_llm = (os.environ.get('KB_VIDEO_LLM')
                     or str(_ps.get('video_llm_model') or '')
                     or 'qwen3.5:9b')
        if _p_kind == 'api' and _p_model:
            cfg = api_config_with_model(ai_config(_ps), _p_model)
            if not cfg and progress:
                progress('知识点提取选了云端 API（%s），但没配置 API Key，改用本地…' % _p_model)
        elif _p_kind == 'local' and _p_model:
            video_llm = _p_model
        elif _p_kind == '':
            cfg = ai_config(_ps) if bool(_ps.get('video_use_api', True)) else None
        done = False
        if cfg:
            try:
                points = extract_video_points_api(cfg, transcript, vision_text,
                                                  names, progress=progress,
                                                  description=description)
                done = True
            except Exception as exc:
                extract_error = 'API：%s' % str(exc)[:120]
                if progress:
                    progress('API 提取失败（%s），改用本地模型…' % str(exc)[:80])
        if not done:
            try:
                points = extract_video_points(
                    ollama, transcript, vision_text, names, progress=progress,
                    model=video_llm, description=description)
                extract_error = ''
            except Exception as exc:
                extract_error = str(exc)
                if progress:
                    progress('知识点提取失败：%s' % extract_error[:80])
        if points:
            _cache_write_json(os.path.join(cache_dir, 'points.json'),
                              {'sig': pts_sig, 'points': points})

    added = []
    if points:
        try:
            store.conn.execute(
                'UPDATE items SET archived=1 WHERE source=? AND archived=0',
                (video_path,))
            store.conn.commit()
        except Exception:
            pass
        names = [row['name'] for row in store.categories()]
        for point in points:
            category_id = None
            name = point.get('category') or ''
            if name in names:
                category_id = store.category_by_name(name)['id']
            elif '其他' in names:
                category_id = store.category_by_name('其他')['id']
            tags = list(point.get('tags') or [])
            if '视频' not in tags:
                tags.append('视频')
            _item_id, created = store.add_item(
                point['title'], point['content'], category_id, tags, source=video_path)
            if created:
                added.append(point['title'])

    raw_id = None
    if keep_raw or not points:
        parts = ['## 语音转录', transcript or '（没有识别到语音内容）']
        if with_vision:
            parts += ['', '## 画面摘要', vision_text or '（没有抽取到画面）']
        if description:
            parts += ['', '## 视频简介', description]
        raw_title = title if not points else '视频原文：' + title
        raw_id, _raw_created = store.add_item(
            raw_title, '\n'.join(parts), None, ['视频'], source=video_path)

    shutil.rmtree(cache_dir, ignore_errors=True)
    return {'item_id': raw_id, 'created': bool(added) or bool(raw_id),
            'title': title, 'points': added, 'chars': len(transcript),
            'language': language, 'extract_error': extract_error,
            'subtitles': subtitle_paths, 'subtitle_error': subtitle_error}


# ------------------------------------------------------------------ 命令行
def _split_tags(text):
    if not text:
        return []
    return [t.strip() for t in re.split(r'[,，;；]', text) if t.strip()]


def _resolve_category(store, name):
    if not name:
        return None
    row = store.category_by_name(name)
    return row['id'] if row else None


def cmd_stats(store):
    stats = store.stats()
    print('库文件：%s' % store.path)
    print('条目：%d' % stats['items'])
    print('收件箱：%d' % stats['inbox'])
    print('分类：%d' % stats['categories'])
    print('标签：%d' % stats['tags'])
    print('问句历史：%d' % stats['questions'])
    return 0


def cmd_list_categories(store):
    for row in store.categories():
        print('%3d  %-12s  %d 条' % (row['id'], row['name'], row['item_count']))
    return 0


def cmd_list_tags(store):
    for row in store.tags_with_counts(limit=200):
        print('%-20s  %d' % (row['name'], row['item_count']))
    return 0


def cmd_add(store, args):
    content = args.content
    if args.content_file:
        content = read_text_file(args.content_file)
    if content == '-':
        content = sys.stdin.read()
    if not content and not args.title:
        print('要么给 --content / --content-file，要么给 --title。', file=sys.stderr)
        return 2
    category_id = _resolve_category(store, args.category)
    item_id, created = store.add_item(args.title or '', content or '',
                                      category_id, _split_tags(args.tags),
                                      source=args.source or '命令行')
    print(('已加入 #%d' % item_id) if created else ('已存在（内容重复）#%d' % item_id))
    return 0


def cmd_import(store, args):
    result = import_path(store, args.import_path, category=args.category,
                         mode=args.import_mode, tags=_split_tags(args.tags))
    print('导入完成：文件 %d 个，新增 %d 条，跳过重复 %d 条。' % (
        result['files'], result['added'], result['skipped']))
    return 0


def cmd_ask(store, index, args):
    category_id = _resolve_category(store, args.category) if args.category else None
    if args.category and category_id is None:
        print('没有这个分类：%s' % args.category, file=sys.stderr)
        return 2
    try:
        results = index.search(args.ask, top_k=args.top, category_id=category_id,
                               tag=args.tag, starred=args.starred)
    except Exception as exc:
        print('检索失败：%s' % exc, file=sys.stderr)
        return 2
    if not results:
        print('没有命中。试试换个说法，或把相关知识先放进仓库。')
        return 1
    top_score = results[0]['score'] or 1.0
    for rank, item in enumerate(results, 1):
        rel = int(round(item['score'] / top_score * 100))
        meta = ' · '.join(x for x in (item['category_name'] or '收件箱',
                                      item['tags_text'] or '', item['updated_at'] or '') if x)
        print('%d. [相对相关度 %d] %s' % (rank, rel, item['title']))
        print('   %s' % meta)
        if item['snippet']:
            print('   %s' % item['snippet'])
        if item['matched']:
            print('   命中：%s' % '、'.join(item['matched'][:6]))
        print('')
    if args.ai:
        config = ai_config()
        if not config:
            print('AI 不可用：没有找到 API Key（DEEPSEEK_API_KEY / OPENAI_API_KEY）。',
                  file=sys.stderr)
            return 2
        print('正在让 AI 回答（优先参考以上资料，可自主作答/联网搜索）…')
        try:
            answer = ai_answer(args.ask, results, config, max_items=min(8, args.top))
        except Exception as exc:
            print('AI 调用失败：%s' % exc, file=sys.stderr)
            return 2
        print('\n—— AI 总结 ——\n')
        print(answer)
        store.save_question(args.ask, answer, [r['id'] for r in results])
    else:
        store.save_question(args.ask, '', [r['id'] for r in results])
    return 0


def cmd_check_ai():
    ok, detail = ai_check()
    print(('AI 可用：' if ok else 'AI 不可用：') + detail)
    return 0 if ok else 2


def _ollama_client(args):
    return OllamaClient(chat_model=args.model or 'qwen3.5:27b',
                        embed_model=args.embed_model or 'bge-m3:latest')


def cmd_ollama_check(args):
    client = _ollama_client(args)
    names = client.ensure()
    print('Ollama ：%s' % client.base)
    print('模型   ：%s' % '、'.join(names))
    print('对话   ：%s' % client.resolve_chat_model())
    embed = client.resolve_embed_model()
    print('向量   ：%s' % (embed or '没有（建议 ollama pull bge-m3）'))
    return 0


def cmd_build_index(store, args):
    client = _ollama_client(args)
    sem = SemanticIndex(store, client)
    missing = sem.missing_count()
    print('语义索引：缺 %d 条，开始生成…' % missing)
    def progress(done, total):
        print('  %d/%d' % (done, total))
    count = sem.build_missing(progress=progress)
    print('完成：本次补 %d 条，现有向量 %d 条。' % (count, len(sem.ids)))
    return 0


def cmd_classify(store, args):
    client = _ollama_client(args)
    categories = [row['name'] for row in store.categories()]
    data = client.classify('', args.classify, categories)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_ask_local(store, args):
    client = _ollama_client(args)
    sem = SemanticIndex(store, client)
    missing = sem.missing_count()
    if missing:
        print('语义索引：正在补 %d 条（首次会慢一点）…' % missing)
        sem.build_missing(progress=lambda done, total: print('  %d/%d' % (done, total)))
    category_id = _resolve_category(store, args.category) if args.category else None
    started = time.time()
    try:
        results, meta = local_retrieve(
            store, SearchIndex(store), sem, client, args.ask, top_k=args.top,
            category_id=category_id, tag=args.tag, starred=args.starred,
            progress=lambda text: print('  · ' + text))
    except Exception as exc:
        print('本地检索失败：%s' % exc, file=sys.stderr)
        return 2
    elapsed = time.time() - started
    print('\n本地检索：%d 条 · 词法 %d · 语义 %d · %s · %.1fs' % (
        len(results), meta.get('lexical', 0), meta.get('semantic', 0),
        '重排完成' if meta.get('reranked') else '未重排', elapsed))
    if meta.get('reason'):
        print('重排理由：%s' % meta['reason'])
    if meta.get('error'):
        print('重排失败：%s' % meta['error'], file=sys.stderr)
    for rank, item in enumerate(results, 1):
        print('%d. [相对 %d%%] %s' % (rank, item.get('relative', 0), item['title']))
        print('   %s · %s' % (item['category_name'] or '收件箱', item['tags_text'] or '无'))
        if item.get('snippet'):
            print('   %s' % item['snippet'])
    answer = ''
    if args.answer:
        if not results:
            print('没有命中，无法回答。', file=sys.stderr)
            return 1
        print('\n本地模型回答（qwen3.5）…')
        try:
            answer = client.answer(args.ask, results[:5])
        except Exception as exc:
            print('本地回答失败：%s' % exc, file=sys.stderr)
            return 2
        print('\n—— 本地模型回答 ——\n')
        print(answer)
    store.save_question(args.ask, answer, [r['id'] for r in results])
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog='知识仓库.py',
        description='本地知识仓库：收件箱 → 分拣 → 检索 / AI 总结。不带参数打开图形界面。')
    parser.add_argument('--db', default=DEFAULT_DB, help='数据库路径（默认同目录 知识仓库.db）')
    parser.add_argument('--gui', action='store_true', help='打开图形界面')
    parser.add_argument('--add', dest='add', action='store_true', help='新增一条知识')
    parser.add_argument('--title', help='标题（不填则取正文第一行）')
    parser.add_argument('--content', help='正文；传 - 表示从标准输入读')
    parser.add_argument('--content-file', help='从文件读正文')
    parser.add_argument('--category', help='分类名（不存在会自动创建）')
    parser.add_argument('--tags', help='标签，逗号分隔')
    parser.add_argument('--source', help='来源说明（文件名 / URL / 书名…）')
    parser.add_argument('--import', dest='import_path', help='导入文件或目录')
    parser.add_argument('--import-mode', choices=('file', 'blank', 'line'), default='file',
                        help='file=一个文件一条；blank=按空行切；line=按行切')
    parser.add_argument('--ask', help='向知识库提问')
    parser.add_argument('--top', type=int, default=8, help='返回条数（默认 8）')
    parser.add_argument('--tag', help='只在这个标签里检索')
    parser.add_argument('--starred', action='store_true', help='只检索星标条目')
    parser.add_argument('--ai', action='store_true', help='检索后用 AI 回答问题（优先参考命中资料）')
    parser.add_argument('--stats', action='store_true', help='看库存统计')
    parser.add_argument('--list-categories', action='store_true', help='列出分类')
    parser.add_argument('--list-tags', action='store_true', help='列出标签')
    parser.add_argument('--export', metavar='目录', help='导出整库为 Markdown')
    parser.add_argument('--backup', action='store_true', help='在线备份数据库')
    parser.add_argument('--backup-dir', help='备份目录（默认 备份/）')
    parser.add_argument('--check-ai', action='store_true', help='检查 AI Key / 接口是否可用')
    parser.add_argument('--local', action='store_true', help='用本地 Ollama 模型检索（配合 --ask）')
    parser.add_argument('--answer', action='store_true', help='本地检索后再让本地模型回答')
    parser.add_argument('--build-index', action='store_true', help='生成/更新 bge-m3 语义索引')
    parser.add_argument('--classify', metavar='文本', help='用本地模型给一段文本建议分类/标签')
    parser.add_argument('--ollama-check', action='store_true', help='检查 Ollama / 模型 / 向量模型')
    parser.add_argument('--model', help='本地对话模型（默认 qwen3.5:27b）')
    parser.add_argument('--embed-model', help='本地向量模型（默认 bge-m3:latest）')
    return parser


def main(argv=None):
    global sys
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8')
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.gui or (argv is None and len(sys.argv) == 1):
        return run_gui(os.path.abspath(args.db))
    store = Store(args.db)
    if args.stats:
        return cmd_stats(store)
    if args.list_categories:
        return cmd_list_categories(store)
    if args.list_tags:
        return cmd_list_tags(store)
    if args.add:
        return cmd_add(store, args)
    if args.import_path:
        return cmd_import(store, args)
    if args.ollama_check:
        return cmd_ollama_check(args)
    if args.build_index:
        return cmd_build_index(store, args)
    if args.classify:
        return cmd_classify(store, args)
    if args.ask and args.local:
        return cmd_ask_local(store, args)
    if args.ask:
        return cmd_ask(store, SearchIndex(store), args)
    if args.export:
        count = store.export_markdown(args.export)
        print('已导出 %d 条到 %s' % (count, os.path.abspath(args.export)))
        return 0
    if args.backup:
        path = store.backup(args.backup_dir)
        print('已备份到 %s。' % path)
        return 0
    if args.check_ai:
        return cmd_check_ai()
    parser.print_help()
    return 0


# ------------------------------------------------------------------ 图形界面
def run_gui(db_path):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter import font as tkfont

    background = os.environ.get('KB_BACKGROUND', '') == '1'
    instance_mutex = None
    already_running = False
    if os.name == 'nt':
        try:
            import ctypes
            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            instance_mutex = kernel32.CreateMutexW(
                None, False, 'Local\\KnowledgeWarehouse_SingleInstance')
            if instance_mutex and ctypes.get_last_error() == 183:
                already_running = True
        except Exception:
            already_running = False
    if already_running:
        try:
            warn = tk.Tk()
            warn.withdraw()
            messagebox.showinfo(
                '知识仓库',
                '知识仓库已经在后台运行了。\n点右下角托盘图标即可打开窗口。')
            warn.destroy()
        except Exception:
            pass
        return 0

    settings = load_settings()
    style_font = ('Microsoft YaHei UI', 10)

    def start_web_bridge(app):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlparse, parse_qs

        token = str(app.settings.get('web_token') or '').strip()
        if len(token) < 12:
            token = hashlib.sha1(os.urandom(16)).hexdigest()[:16]
            app.settings['web_token'] = token
        port = int(app.settings.get('web_port') or 8765)
        html = MOBILE_HTML

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body, ctype='application/json; charset=utf-8'):
                data = body.encode('utf-8') if isinstance(body, str) else body
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if parsed.path in ('/', '/index.html'):
                    if query.get('token', [''])[0] != token:
                        self._send(403, 'forbidden', 'text/plain; charset=utf-8')
                        return
                    self._send(200, html, 'text/html; charset=utf-8')
                    return
                if parsed.path == '/api/reminders':
                    if query.get('token', [''])[0] != token:
                        self._send(403, '{}')
                        return
                    due = due_reminders(app.store)
                    self._send(200, json.dumps({'reminders': [
                        {'date': entry['date'], 'title': entry['item']['title']}
                        for entry in due]}, ensure_ascii=False))
                    return
                self._send(404, '{}')

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b'{}')
                except ValueError:
                    payload = {}
                if payload.get('token') != token:
                    self._send(403, '{}')
                    return
                parsed = urlparse(self.path)
                if parsed.path == '/api/note':
                    text = str(payload.get('text') or '').strip()
                    if not text:
                        self._send(400, json.dumps({'error': '内容为空'}))
                        return
                    try:
                        reminder = validate_reminder(str(payload.get('reminder') or ''))
                    except ValueError:
                        reminder = ''
                    title = derive_title(text)
                    tags = [DIARY_TAG, now_text()[:10]]
                    if reminder:
                        tags.append(REMINDER_PREFIX + reminder)
                    item_id, created = app.store.add_item(
                        title, text, None, tags, source='手机随手记')
                    app.root.after(0, lambda: app.after_change())
                    self._send(200, json.dumps({'ok': True, 'created': created,
                                                'id': item_id}, ensure_ascii=False))
                    return
                if parsed.path == '/api/ask':
                    question = str(payload.get('q') or '').strip()
                    if not question:
                        self._send(400, json.dumps({'error': '问题为空'}))
                        return
                    results = []
                    answer = ''
                    want_answer = bool(payload.get('answer', True))
                    try:
                        results, _meta = local_retrieve(
                            app.store, app.index, app.semantic,
                            app.ollama if want_answer else None, question)
                        web_items = []
                        try:
                            if search_settings(app.settings)[0] != 'off':
                                web_items = make_web_items(web_search(question, limit=3,
                                                                      settings=app.settings), limit=3)
                        except Exception:
                            web_items = []
                        if web_items:
                            prompt_items = list(results[:4]) + list(web_items[:3])
                            shown_sources = prompt_items
                        else:
                            prompt_items = list(results[:5])
                            shown_sources = list(results[:8])
                        if want_answer:
                            answer = app.ollama.answer(
                                question, prompt_items,
                                max_items=max(1, len(prompt_items)))
                    except Exception as exc:
                        answer = '出错：%s' % exc
                        shown_sources = []
                    reminders = []
                    try:
                        seen = {row['id'] for row in results}
                        for hit in app.index.search(question, top_k=5, tag=DIARY_TAG):
                            if hit['id'] in seen:
                                continue
                            reminders.append({'date': (hit.get('updated_at') or '')[:10],
                                              'title': hit['title']})
                            if len(reminders) >= 3:
                                break
                    except Exception:
                        pass
                    self._send(200, json.dumps({
                        'answer': answer,
                        'sources': [{'title': row['title'],
                                     'category': row['category_name'] or '收件箱'}
                                    for row in shown_sources],
                        'reminders': reminders,
                    }, ensure_ascii=False))
                    return
                self._send(404, '{}')

        last_error = None
        for candidate in range(port, port + 6):
            try:
                server = ThreadingHTTPServer(('0.0.0.0', candidate), Handler)
                break
            except OSError as exc:
                last_error = exc
        else:
            raise RuntimeError('端口被占用：%s' % last_error)
        app.settings['web_port'] = candidate
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def _lan_ip():
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.connect(('8.8.8.8', 80))
                ip = sock.getsockname()[0]
                sock.close()
                return ip
            except Exception:
                return '127.0.0.1'

        return server, 'http://%s:%d/?token=%s' % (_lan_ip(), candidate, token)

    MOBILE_HTML = '''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>知识仓库</title>
<style>
body{font-family:-apple-system,"Microsoft YaHei",sans-serif;margin:0;background:#f7f7f7;color:#222}
.wrap{max-width:720px;margin:0 auto;padding:14px}
h1{font-size:18px;margin:8px 0 12px}
textarea,input,button{font-size:16px}
textarea{width:100%;box-sizing:border-box;padding:10px;border:1px solid #ccc;border-radius:10px;background:#fff}
button{padding:10px 16px;border:0;border-radius:10px;background:#1a73e8;color:#fff;margin-top:8px}
.card{background:#fff;border:1px solid #e5e5e5;border-radius:12px;padding:12px;margin:12px 0;white-space:pre-wrap;line-height:1.6}
.muted{color:#888;font-size:13px}
.row{display:flex;gap:8px;align-items:center;margin-top:8px;flex-wrap:wrap}
</style></head><body><div class="wrap">
<h1>知识仓库</h1>
<div id="due" class="muted"></div>
<div class="card" id="answer" style="display:none"></div>
<textarea id="q" rows="3" placeholder="问一个问题…"></textarea>
<div class="row"><label><input type="checkbox" id="gen" checked> 生成回答</label><button onclick="ask()">提问</button></div>
<hr style="margin:18px 0;border:0;border-top:1px solid #e5e5e5">
<textarea id="note" rows="3" placeholder="随手记一条…"></textarea>
<div class="row"><input type="date" id="rem"><button onclick="saveNote()">记下</button></div>
<div id="status" class="muted"></div>
<script>
const token = new URLSearchParams(location.search).get('token') || '';
const $ = id => document.getElementById(id);
function setStatus(t){ $('status').textContent = t || ''; }
async function post(path, data){
  data.token = token;
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)});
  if(!r.ok) throw new Error('HTTP ' + r.status);
  return await r.json();
}
async function loadDue(){
  try{
    const r = await fetch('/api/reminders?token=' + encodeURIComponent(token));
    const d = await r.json();
    if(d.reminders && d.reminders.length){
      $('due').textContent = '今天到期：' + d.reminders.map(x => x.date + ' ' + x.title).join('；');
    }
  }catch(e){}
}
async function ask(){
  const q = $('q').value.trim(); if(!q) return;
  $('answer').style.display='block'; $('answer').textContent='检索中…';
  try{
    const d = await post('/api/ask', {q, answer: $('gen').checked});
    let text = d.answer || '（没有生成回答）';
    if(d.sources && d.sources.length){
      text += '\n\n依据：\n' + d.sources.map((s,i)=>'【'+(i+1)+'】'+s.title+'　'+(s.category||'收件箱')).join('\n');
    }
    if(d.reminders && d.reminders.length){
      text += '\n\n相关随记：\n' + d.reminders.map(r=>'· '+r.date+' '+r.title).join('\n');
    }
    $('answer').textContent = text;
  }catch(e){ $('answer').textContent = '出错：' + e.message; }
  loadDue();
}
async function saveNote(){
  const text = $('note').value.trim(); if(!text) return;
  setStatus('保存中…');
  try{
    await post('/api/note', {text, reminder: $('rem').value});
    $('note').value=''; $('rem').value='';
    setStatus('已记下');
  }catch(e){ setStatus('出错：'+e.message); }
  loadDue();
}
loadDue();
</script></div></body></html>'''
    # 设计令牌参考 C:\Users\27071\Desktop\LeiBox-main\LeiBox-main\src\app\globals.css
    UI_FONT = 'Microsoft YaHei UI'
    BG = '#f4f4f5'
    CARD = '#ffffff'
    LINE = '#e4e4e7'
    MUTED = '#71717a'
    SUBTLE = '#a1a1aa'
    INK = '#18181b'
    ACCENT = '#2563eb'
    SELECT = '#ececee'

    def _hex_rgb(color):
        color = str(color or '#000000').lstrip('#')
        if len(color) == 3:
            color = ''.join(ch * 2 for ch in color)
        try:
            return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))
        except Exception:
            return (0, 0, 0)


    def _rgb_hex(rgb):
        return '#%02x%02x%02x' % tuple(max(0, min(255, int(round(v)))) for v in rgb)


    def _mix_color(c1, c2, t):
        a = _hex_rgb(c1)
        b = _hex_rgb(c2)
        t = max(0.0, min(1.0, float(t)))
        return _rgb_hex(tuple(a[i] + (b[i] - a[i]) * t for i in range(3)))


    def _parent_bg(widget):
        try:
            return str(widget.cget('bg'))
        except Exception:
            return BG


    def _rounded_points(x1, y1, x2, y2, r, steps=8):
        r = max(0.0, min(float(r), (x2 - x1) / 2.0, (y2 - y1) / 2.0))
        pts = []
        for cx, cy, start in ((x1 + r, y1 + r, 180), (x2 - r, y1 + r, 270),
                              (x2 - r, y2 - r, 0), (x1 + r, y2 - r, 90)):
            for i in range(steps + 1):
                a = math.radians(start + 90.0 * i / steps)
                pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))
        return pts


    def _round_rect(canvas, x1, y1, x2, y2, r, **kwargs):
        return canvas.create_polygon(_rounded_points(x1, y1, x2, y2, r), **kwargs)


    class RoundedButton(tk.Canvas):
        THEMES = {
            'primary': {'fill': INK, 'hover': '#2f2f35', 'press': '#0f0f10',
                        'fg': '#fafafa', 'border': INK, 'border_hover': INK,
                        'dis_fill': '#e4e4e7', 'dis_fg': SUBTLE, 'dis_border': '#e4e4e7'},
            'secondary': {'fill': CARD, 'hover': '#f4f4f5', 'press': '#e9e9ec',
                          'fg': INK, 'border': LINE, 'border_hover': '#c9c9cc',
                          'dis_fill': '#fafafa', 'dis_fg': SUBTLE, 'dis_border': '#ececee'},
            'ghost': {'fill': None, 'hover': '#e7e7ea', 'press': '#ddddE1',
                      'fg': '#3f3f46', 'border': None, 'border_hover': None,
                      'dis_fill': None, 'dis_fg': SUBTLE, 'dis_border': None},
        }

        def __init__(self, parent, text='', command=None, kind='secondary',
                     font=None, height=34, padx=14, min_width=0, radius=10,
                     state='normal'):
            self._parent_bg = _parent_bg(parent)
            super().__init__(parent, width=10, height=height, bg=self._parent_bg,
                             highlightthickness=0, bd=0, cursor='hand2', takefocus=1)
            self._kind = kind
            self._font = font or (UI_FONT, 9)
            self._text = str(text or '')
            self._command = command
            self._height = int(height)
            self._padx = int(padx)
            self._min_width = int(min_width)
            self._radius = int(radius)
            self._state = 'disabled' if str(state) == 'disabled' else 'normal'
            self._hover = False
            self._pressed = False
            self._focused = False
            self._anim_job = None
            self._fill_anim_from = self._theme_fill(self._target_fill())
            self._fill_now = self._fill_anim_from
            self._width = max(self._min_width, 20)
            self.bind('<Enter>', self._on_enter)
            self.bind('<Leave>', self._on_leave)
            self.bind('<ButtonPress-1>', self._on_press)
            self.bind('<ButtonRelease-1>', self._on_release)
            self.bind('<Return>', lambda _e: self.invoke())
            self.bind('<space>', lambda _e: self.invoke())
            self.bind('<FocusIn>', self._on_focus_in)
            self.bind('<FocusOut>', self._on_focus_out)
            self._relayout()

        def _theme(self):
            return self.THEMES.get(self._kind, self.THEMES['secondary'])

        def _theme_fill(self, color):
            if color is None:
                return self._parent_bg
            return color

        def _target_fill(self):
            th = self._theme()
            if self._state == 'disabled':
                return th['dis_fill']
            if self._pressed:
                return th['press']
            if self._hover:
                return th['hover']
            return th['fill']

        def _relayout(self):
            try:
                fnt = tkfont.Font(font=self._font)
                text_w = fnt.measure(self._text)
            except Exception:
                text_w = len(self._text) * 12
            self._width = max(self._min_width, text_w + 2 * self._padx)
            try:
                super().configure(width=self._width, height=self._height)
            except Exception:
                pass
            self._redraw()

        def _animate_fill(self):
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except Exception:
                    pass
                self._anim_job = None
            self._fill_anim_from = self._fill_now
            self._anim_start = time.time()
            self._anim_to = self._theme_fill(self._target_fill())
            self._anim_step()

        def _anim_step(self):
            t = (time.time() - self._anim_start) / 0.14
            if t >= 1.0:
                self._fill_now = self._anim_to
                self._anim_job = None
            else:
                eased = 1.0 - (1.0 - t) ** 3
                self._fill_now = _mix_color(self._fill_anim_from, self._anim_to, eased)
                self._anim_job = self.after(16, self._anim_step)
            self._redraw()

        def _redraw(self):
            try:
                self.delete('all')
                th = self._theme()
                disabled = self._state == 'disabled'
                w, h = self._width, self._height
                off = 1 if (self._pressed and not disabled) else 0
                fill = self._fill_now
                border = th['dis_border'] if disabled else (
                    th['border_hover'] if (self._hover and not disabled) else th['border'])
                border = self._theme_fill(border)
                _round_rect(self, 0.5, 0.5 + off, w - 0.5, h - 0.5 + off, self._radius,
                            fill=fill, outline=border, width=1)
                fg = th['dis_fg'] if disabled else th['fg']
                self.create_text(w / 2.0, (h - 1) / 2.0 + off, text=self._text, fill=fg,
                                 font=self._font)
                if self._focused and not disabled:
                    _round_rect(self, 1.5, 1.5, w - 1.5, h - 1.5, self._radius - 1,
                                fill='', outline='#a1a1aa', width=1)
            except Exception:
                pass

        def _on_enter(self, _e=None):
            self._hover = True
            if self._state != 'disabled':
                self._animate_fill()

        def _on_leave(self, _e=None):
            self._hover = False
            self._pressed = False
            self._animate_fill()

        def _on_press(self, _e=None):
            if self._state == 'disabled':
                return
            self._pressed = True
            self._animate_fill()

        def _on_release(self, event):
            if self._state == 'disabled' or not self._pressed:
                return
            self._pressed = False
            inside = (0 <= event.x <= self._width and 0 <= event.y <= self._height)
            self._hover = bool(inside)
            self._animate_fill()
            if inside:
                self.invoke()

        def _on_focus_in(self, _e=None):
            self._focused = True
            self._redraw()

        def _on_focus_out(self, _e=None):
            self._focused = False
            self._redraw()

        def invoke(self):
            if self._state == 'disabled':
                return None
            if callable(self._command):
                return self._command()
            return None

        def configure(self, cnf=None, **kw):
            if isinstance(cnf, dict):
                kw = dict(cnf, **kw)
                cnf = None
            changed = False
            if 'text' in kw:
                self._text = str(kw.pop('text') or '')
                changed = True
            if 'state' in kw:
                self._state = 'disabled' if str(kw.pop('state')) == 'disabled' else 'normal'
                changed = True
                try:
                    super().configure(cursor='arrow' if self._state == 'disabled' else 'hand2')
                except Exception:
                    pass
            if 'command' in kw:
                self._command = kw.pop('command')
            if changed:
                self._hover = False
                self._pressed = False
                self._fill_now = self._theme_fill(self._target_fill())
                self._relayout()
                if kw:
                    super().configure(**kw)
                return None
            if cnf is not None and not kw:
                return super().configure(cnf)
            if kw:
                return super().configure(**kw)
            return super().configure()

        config = configure


    class PillLabel(tk.Canvas):
        def __init__(self, parent, text='', font=None, height=28, padx=12,
                     fill=CARD, border=LINE, fg=MUTED):
            self._parent_bg = _parent_bg(parent)
            super().__init__(parent, width=10, height=height, bg=self._parent_bg,
                             highlightthickness=0, bd=0)
            self._font = font or (UI_FONT, 9)
            self._height = int(height)
            self._padx = int(padx)
            self._fill = fill
            self._border = border
            self._fg = fg
            self._text = str(text or '')
            self._width = 30
            self.bind('<Configure>', lambda _e: self._redraw())
            self.set_text(self._text)

        def set_text(self, text):
            self._text = str(text or '')
            try:
                fnt = tkfont.Font(font=self._font)
                w = fnt.measure(self._text) + 2 * self._padx
            except Exception:
                w = len(self._text) * 12 + 2 * self._padx
            self._width = max(24, w)
            try:
                super().configure(width=self._width, height=self._height)
            except Exception:
                pass
            self._redraw()

        def _redraw(self):
            try:
                self.delete('all')
                w = max(self._width, self.winfo_width())
                h = self._height
                _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, h / 2.0,
                            fill=self._fill, outline=self._border, width=1)
                self.create_text(w / 2.0, h / 2.0, text=self._text, fill=self._fg,
                                 font=self._font)
            except Exception:
                pass


    class RoundedEntry(tk.Canvas):
        def __init__(self, parent, textvariable=None, width_chars=30, font=None,
                     height=32, radius=8):
            self._parent_bg = _parent_bg(parent)
            f = font or (UI_FONT, 9)
            try:
                w = max(78, tkfont.Font(font=f).measure('0') * int(width_chars) + 20)
            except Exception:
                w = int(width_chars) * 9 + 24
            super().__init__(parent, width=w, height=height, bg=self._parent_bg,
                             highlightthickness=0, bd=0, cursor='xterm', takefocus=0)
            self._cw = int(w)
            self._h = int(height)
            self._radius = int(radius)
            self._hover = False
            self._focused = False
            self._border_now = LINE
            self._anim_job = None
            self.entry = tk.Entry(self, textvariable=textvariable, bd=0, relief='flat',
                                  highlightthickness=0, bg=CARD, fg=INK,
                                  insertbackground=INK, font=f,
                                  selectbackground=INK, selectforeground='#ffffff',
                                  disabledbackground='#fafafa', disabledforeground=SUBTLE)
            self._cwin = self.create_window(12, self._h // 2, window=self.entry,
                                           anchor='w', width=self._cw - 24)
            self.entry.bind('<FocusIn>', self._on_focus_in, add='+')
            self.entry.bind('<FocusOut>', self._on_focus_out, add='+')
            self.bind('<Enter>', self._on_enter)
            self.bind('<Leave>', self._on_leave)
            self.bind('<Button-1>', lambda _e: self.entry.focus_set())
            self.bind('<Configure>', self._on_configure)
            self._redraw()

        def _on_configure(self, event):
            try:
                w = max(20, event.width)
                self._cw = w
                self.coords(self._cwin, 12, self._h // 2)
                self.itemconfigure(self._cwin, width=max(10, w - 24))
                self._redraw()
            except Exception:
                pass

        def _target_border(self):
            if self._focused:
                return INK
            if self._hover:
                return '#c9c9cc'
            return LINE

        def _animate_border(self):
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except Exception:
                    pass
                self._anim_job = None
            self._border_from = self._border_now
            self._border_to = self._target_border()
            self._border_start = time.time()
            self._border_step()

        def _border_step(self):
            t = (time.time() - self._border_start) / 0.14
            if t >= 1.0:
                self._border_now = self._border_to
                self._anim_job = None
            else:
                eased = 1.0 - (1.0 - t) ** 3
                self._border_now = _mix_color(self._border_from, self._border_to, eased)
                self._anim_job = self.after(16, self._border_step)
            self._redraw()

        def _redraw(self):
            try:
                tk.Canvas.delete(self, 'bg')
                w = max(self._cw, self.winfo_width()) if self.winfo_width() > 1 else self._cw
                h = self._h
                _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, self._radius,
                            fill=CARD, outline=self._border_now, width=1, tags='bg')
                self.tag_lower('bg')
            except Exception:
                pass

        def _on_enter(self, _e=None):
            self._hover = True
            self._animate_border()

        def _on_leave(self, _e=None):
            self._hover = False
            self._animate_border()

        def _on_focus_in(self, _e=None):
            self._focused = True
            self._animate_border()

        def _on_focus_out(self, _e=None):
            self._focused = False
            self._animate_border()

        def get(self):
            return self.entry.get()

        def delete(self, first, last=None):
            return self.entry.delete(first, last)

        def insert(self, index, text):
            return self.entry.insert(index, text)

        def focus_set(self):
            return self.entry.focus_set()

        def bind_entry(self, sequence, func, add=None):
            return self.entry.bind(sequence, func, add)


    class _ToggleBase(tk.Canvas):
        def __init__(self, parent, text, variable, value=None, font=None, command=None):
            self._parent_bg = _parent_bg(parent)
            super().__init__(parent, width=10, height=26, bg=self._parent_bg,
                             highlightthickness=0, bd=0, cursor='hand2', takefocus=1)
            self._text = str(text or '')
            self._variable = variable
            self._value = value
            self._command = command
            self._font = font or (UI_FONT, 9)
            self._enabled = True
            self._hover = False
            self._anim_job = None
            try:
                text_w = tkfont.Font(font=self._font).measure(self._text)
            except Exception:
                text_w = len(self._text) * 12
            self._width = 20 + 8 + text_w + 2
            super().configure(width=self._width, height=26)
            try:
                self._trace_id = variable.trace_add('write', self._on_var_change)
            except Exception:
                self._trace_id = None
            self.bind('<Button-1>', self._on_click)
            self.bind('<Enter>', self._on_enter)
            self.bind('<Leave>', self._on_leave)
            self.bind('<Return>', lambda _e: self._toggle())
            self.bind('<space>', lambda _e: self._toggle())
            self._anim_val = 1.0 if self._selected() else 0.0
            self._redraw()

        def _selected(self):
            try:
                val = self._variable.get()
            except Exception:
                return False
            if self._value is not None and not isinstance(self._variable, tk.BooleanVar):
                return str(val) == str(self._value)
            return bool(val)

        def _toggle(self):
            if not self._enabled:
                return
            changed = False
            try:
                if isinstance(self._variable, tk.BooleanVar):
                    self._variable.set(not bool(self._variable.get()))
                else:
                    self._variable.set(self._value)
                changed = True
            except Exception:
                pass
            if changed and callable(self._command):
                try:
                    self._command()
                except Exception:
                    pass

        def _on_click(self, _e=None):
            self._toggle()

        def _on_enter(self, _e=None):
            self._hover = True
            self._redraw()

        def _on_leave(self, _e=None):
            self._hover = False
            self._redraw()

        def _on_var_change(self, *_args):
            try:
                if not self.winfo_exists():
                    return
                target = 1.0 if self._selected() else 0.0
                self._animate_to(target)
            except Exception:
                pass

        def _animate_to(self, target):
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except Exception:
                    pass
                self._anim_job = None
            if target == self._anim_val:
                return
            self._anim_from = float(self._anim_val or 0.0)
            self._anim_to = float(target)
            self._anim_start = time.time()
            self._anim_step()

        def _anim_step(self):
            t = (time.time() - self._anim_start) / 0.14
            if t >= 1.0:
                self._anim_val = self._anim_to
                self._anim_job = None
            else:
                eased = 1.0 - (1.0 - t) ** 3
                self._anim_val = self._anim_from + (self._anim_to - self._anim_from) * eased
                self._anim_job = self.after(16, self._anim_step)
            self._redraw()

        def _indicator_colors(self):
            val = max(0.0, min(1.0, float(self._anim_val or 0.0)))
            if not self._enabled:
                return '#fafafa', '#e4e4e7', val
            fill = _mix_color(CARD, INK, val)
            if val > 0.05:
                outline = INK
            elif self._hover:
                outline = '#a1a1aa'
            else:
                outline = '#d4d4d8'
            return fill, outline, val

        def _redraw(self):
            try:
                self.delete('all')
                cy = 13
                fill, outline, val = self._indicator_colors()
                self._draw_indicator(cy, fill, outline, val)
                fg = INK if self._enabled else SUBTLE
                self.create_text(26, cy, text=self._text, anchor='w', fill=fg,
                                 font=self._font)
            except Exception:
                pass

        def _draw_indicator(self, cy, fill, outline, val):
            raise NotImplementedError

        def configure(self, cnf=None, **kw):
            if isinstance(cnf, dict):
                kw = dict(cnf, **kw)
                cnf = None
            if 'state' in kw:
                self._enabled = str(kw.pop('state')) != 'disabled'
                try:
                    super().configure(cursor='hand2' if self._enabled else 'arrow')
                except Exception:
                    pass
                self._redraw()
            if 'text' in kw:
                self._text = str(kw.pop('text') or '')
                try:
                    self._width = 20 + 8 + tkfont.Font(font=self._font).measure(self._text) + 2
                    super().configure(width=self._width)
                except Exception:
                    pass
                self._redraw()
            if cnf is not None and not kw:
                return super().configure(cnf)
            if kw:
                return super().configure(**kw)
            if cnf is None:
                return None
            return super().configure()

        config = configure


    class ToggleCheck(_ToggleBase):
        def _draw_indicator(self, cy, fill, outline, val):
            _round_rect(self, 2, cy - 8, 18, cy + 8, 5, fill=fill, outline=outline, width=1)
            if val > 0.55:
                self.create_line(6, cy + 0.5, 9, cy + 3.5, 14, cy - 3,
                                 fill='#ffffff', width=2, capstyle='round', joinstyle='round')


    class ToggleRadio(_ToggleBase):
        def _draw_indicator(self, cy, fill, outline, val):
            self.create_oval(2, cy - 8, 18, cy + 8, fill=fill, outline=outline, width=1)
            if val > 0.55:
                self.create_oval(8, cy - 2.5, 12, cy + 2.5, fill='#ffffff', outline='')


    class RoundedProgress(tk.Canvas):
        def __init__(self, parent, height=8):
            self._parent_bg = _parent_bg(parent)
            super().__init__(parent, height=height, width=10, bg=self._parent_bg,
                             highlightthickness=0, bd=0)
            self._h = int(height)
            self._max = 1.0
            self._value = 0.0
            self._shown = 0.0
            self._target = 0.0
            self._job = None
            self.bind('<Configure>', lambda _e: self._redraw())

        def _animate(self):
            if self._job is not None:
                try:
                    self.after_cancel(self._job)
                except Exception:
                    pass
                self._job = None
            self._step()

        def _step(self):
            diff = self._target - self._shown
            if abs(diff) < 0.002:
                self._shown = self._target
                self._job = None
                self._redraw()
                return
            self._shown += diff * 0.28
            self._redraw()
            self._job = self.after(16, self._step)

        def _redraw(self):
            try:
                self.delete('all')
                w = self.winfo_width()
                if w <= 1:
                    return
                h = self._h
                _round_rect(self, 0, 0, w, h, h / 2.0, fill='#e4e4e7', outline='')
                if self._shown > 0.001:
                    fw = max(float(h), w * max(0.0, min(1.0, self._shown)))
                    _round_rect(self, 0, 0, min(w, fw), h, h / 2.0, fill=INK, outline='')
            except Exception:
                pass

        def configure(self, cnf=None, **kw):
            if isinstance(cnf, dict):
                kw = dict(cnf, **kw)
                cnf = None
            handled = False
            if 'maximum' in kw:
                try:
                    self._max = max(1e-9, float(kw.pop('maximum')))
                except Exception:
                    self._max = 1.0
                handled = True
            if 'value' in kw:
                try:
                    self._value = float(kw.pop('value'))
                except Exception:
                    self._value = 0.0
                handled = True
            if 'mode' in kw:
                kw.pop('mode')
            if handled:
                self._target = max(0.0, min(1.0, self._value / self._max))
                self._animate()
            if cnf is not None and not kw:
                return super().configure(cnf)
            if kw:
                return super().configure(**kw)
            if handled:
                return None
            return super().configure()

        config = configure


    class RoundedPanel(tk.Canvas):
        def __init__(self, parent, padx=1, pady=1, radius=12, fill=CARD,
                     border=LINE, height=240):
            self._parent_bg = _parent_bg(parent)
            super().__init__(parent, bg=self._parent_bg, highlightthickness=0,
                             bd=0, height=height)
            self._padx = int(padx)
            self._pady = int(pady)
            self._radius = int(radius)
            self._fill = fill
            self._border = border
            self.body = tk.Frame(self, bg=fill)
            self._win = self.create_window(self._padx, self._pady, anchor='nw',
                                           window=self.body)
            self.bind('<Configure>', self._redraw)

        def set_border(self, color):
            if color == getattr(self, '_border', None):
                return
            self._border = color
            self._redraw()

        def _redraw(self, _event=None):
            try:
                w = self.winfo_width()
                h = self.winfo_height()
                if w <= 1 or h <= 1:
                    return
                self.delete('bg')
                _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, self._radius,
                            fill=self._fill, outline=self._border, width=1, tags='bg')
                self.tag_lower('bg')
                self.coords(self._win, self._padx, self._pady)
                self.itemconfigure(self._win, width=max(1, w - 2 * self._padx),
                                   height=max(1, h - 2 * self._pady))
            except Exception:
                pass


    class RoundedCard(tk.Canvas):
        def __init__(self, parent, padx=16, pady=14, radius=12, fill=CARD, border=LINE):
            self._parent_bg = _parent_bg(parent)
            super().__init__(parent, bg=self._parent_bg, highlightthickness=0,
                             bd=0, height=1)
            self._padx = int(padx)
            self._pady = int(pady)
            self._radius = int(radius)
            self._fill = fill
            self._border = border
            self.body = tk.Frame(self, bg=fill)
            self._win = self.create_window(self._padx, self._pady, anchor='nw',
                                           window=self.body)
            self.bind('<Configure>', self._on_canvas_configure)
            self.body.bind('<Configure>', self._on_body_configure)
            self.after_idle(self._sync_height)

        def _on_body_configure(self, _event=None):
            self._sync_height()

        def _on_canvas_configure(self, _event=None):
            self._redraw()

        def _sync_height(self):
            try:
                h = max(1, self.body.winfo_reqheight() + 2 * self._pady)
                if int(float(self.cget('height'))) != h:
                    super().configure(height=h)
                self._redraw()
            except Exception:
                pass

        def _redraw(self, _event=None):
            try:
                w = self.winfo_width()
                h = self.winfo_height()
                if w <= 1 or h <= 1:
                    return
                self.delete('bg')
                _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, self._radius,
                            fill=self._fill, outline=self._border, width=1, tags='bg')
                self.tag_lower('bg')
                self.coords(self._win, self._padx, self._pady)
                self.itemconfigure(self._win, width=max(1, w - 2 * self._padx),
                                   height=max(1, h - 2 * self._pady))
            except Exception:
                pass


    class RoundedSelect(tk.Canvas):
        def __init__(self, parent, textvariable, values=(), width_chars=9, font=None,
                     height=32, radius=8):
            self._parent_bg = _parent_bg(parent)
            self._font = font or (UI_FONT, 9)
            self._var = textvariable
            self._values = [str(v) for v in values]
            self._width_chars = int(width_chars)
            self._height = int(height)
            self._radius = int(radius)
            self._enabled = True
            self._hover = False
            self._focused = False
            self._callbacks = {}
            self._border_now = LINE
            self._anim_job = None
            self._cw = 100
            super().__init__(parent, width=self._cw, height=self._height,
                             bg=self._parent_bg, highlightthickness=0, bd=0,
                             cursor='hand2', takefocus=1)
            self._relayout()
            if textvariable is not None:
                try:
                    textvariable.trace_add('write', self._on_var_change)
                except Exception:
                    pass
            super().bind('<Enter>', self._on_enter)
            super().bind('<Leave>', self._on_leave)
            super().bind('<Button-1>', self._on_click)
            super().bind('<Return>', self._open_menu)
            super().bind('<space>', self._open_menu)
            super().bind('<FocusIn>', self._on_focus_in)
            super().bind('<FocusOut>', self._on_focus_out)

        def bind(self, sequence=None, func=None, add=None):
            if sequence == '<<ComboboxSelected>>':
                if func is not None:
                    self._callbacks.setdefault(sequence, []).append(func)
                return ''
            return super().bind(sequence, func, add)

        def _relayout(self):
            try:
                fnt = tkfont.Font(font=self._font)
                cur = str(self._var.get()) if self._var is not None else ''
                widths = [fnt.measure(str(v)) for v in self._values + [cur]]
                tw = max(widths) if widths else 0
                tw = max(tw, fnt.measure('0') * self._width_chars)
            except Exception:
                tw = self._width_chars * 9
            self._cw = max(72, tw + 38)
            try:
                super().configure(width=self._cw, height=self._height)
            except Exception:
                pass
            self._redraw()

        def _target_border(self):
            if self._focused:
                return INK
            if self._hover:
                return '#c9c9cc'
            return LINE

        def _animate_border(self):
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except Exception:
                    pass
                self._anim_job = None
            self._border_from = self._border_now
            self._border_to = self._target_border()
            self._border_start = time.time()
            self._border_step()

        def _border_step(self):
            t = (time.time() - self._border_start) / 0.14
            if t >= 1.0:
                self._border_now = self._border_to
                self._anim_job = None
            else:
                eased = 1.0 - (1.0 - t) ** 3
                self._border_now = _mix_color(self._border_from, self._border_to, eased)
                self._anim_job = self.after(16, self._border_step)
            self._redraw()

        def _redraw(self):
            try:
                self.delete('all')
                w, h = self._cw, self._height
                fill = CARD if self._enabled else '#fafafa'
                _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, self._radius,
                            fill=fill, outline=self._border_now, width=1)
                text = str(self._var.get()) if self._var is not None else ''
                self.create_text(12, h / 2.0, text=text, anchor='w',
                                 fill=INK if self._enabled else SUBTLE,
                                 font=self._font)
                ch = MUTED if self._enabled else '#d4d4d8'
                cy = h / 2.0
                self.create_line(w - 21, cy - 3, w - 15, cy + 3, w - 9, cy - 3,
                                 fill=ch, width=1.6, capstyle='round', joinstyle='round')
            except Exception:
                pass

        def _on_var_change(self, *_args):
            self._redraw()

        def _on_enter(self, _e=None):
            self._hover = True
            if self._enabled:
                self._animate_border()

        def _on_leave(self, _e=None):
            self._hover = False
            self._animate_border()

        def _on_focus_in(self, _e=None):
            self._focused = True
            self._animate_border()

        def _on_focus_out(self, _e=None):
            self._focused = False
            self._animate_border()

        def _on_click(self, _e=None):
            self._open_menu()

        def _open_menu(self, _event=None):
            if not self._enabled:
                return 'break'
            try:
                self.focus_set()
                menu = tk.Menu(self, tearoff=0, bg=CARD, fg=INK,
                               activebackground='#f4f4f5', activeforeground=INK,
                               bd=0, relief='flat', font=self._font)
                for value in self._values:
                    menu.add_radiobutton(label=value, variable=self._var,
                                         value=value,
                                         command=lambda v=value: self._picked(v))
                self._popup = menu
                menu.tk_popup(self.winfo_rootx(), self.winfo_rooty() + self._height + 2)
            except Exception:
                pass
            return 'break'

        def _picked(self, value):
            try:
                if self._var is not None:
                    self._var.set(str(value))
            except Exception:
                pass
            self._redraw()
            event = type('Event', (), {'widget': self, 'x': 0, 'y': 0})()
            for fn in self._callbacks.get('<<ComboboxSelected>>', []):
                try:
                    fn(event)
                except Exception:
                    pass

        def get(self):
            return self._var.get() if self._var is not None else ''

        def set(self, value):
            if self._var is not None:
                self._var.set(str(value))

        def configure(self, cnf=None, **kw):
            if isinstance(cnf, dict):
                kw = dict(cnf, **kw)
                cnf = None
            changed = False
            if 'values' in kw:
                self._values = [str(v) for v in (kw.pop('values') or [])]
                changed = True
            if 'state' in kw:
                self._enabled = str(kw.pop('state')) != 'disabled'
                try:
                    super().configure(cursor='hand2' if self._enabled else 'arrow')
                except Exception:
                    pass
                changed = True
            if changed:
                self._relayout()
            if cnf is not None and not kw:
                return super().configure(cnf)
            if kw:
                return super().configure(**kw)
            if cnf is None:
                return None
            return super().configure()

        config = configure


    class RoundedNumber(tk.Canvas):
        def __init__(self, parent, textvariable, from_=0, to=100, width_chars=5,
                     font=None, height=32, radius=8):
            self._parent_bg = _parent_bg(parent)
            self._font = font or (UI_FONT, 9)
            self._var = textvariable
            self._min = from_
            self._max = to
            self._height = int(height)
            self._radius = int(radius)
            self._enabled = True
            self._hover = False
            self._focused = False
            self._border_now = LINE
            self._anim_job = None
            try:
                w = max(72, tkfont.Font(font=self._font).measure('0') * int(width_chars) + 48)
            except Exception:
                w = int(width_chars) * 9 + 48
            self._cw = int(w)
            super().__init__(parent, width=self._cw, height=self._height,
                             bg=self._parent_bg, highlightthickness=0, bd=0,
                             cursor='xterm', takefocus=0)
            self.entry = tk.Entry(self, textvariable=textvariable, bd=0, relief='flat',
                                  highlightthickness=0, bg=CARD, fg=INK,
                                  insertbackground=INK, font=self._font,
                                  selectbackground=INK, selectforeground='#ffffff',
                                  disabledbackground='#fafafa', disabledforeground=SUBTLE)
            self._cwin = self.create_window(10, self._height // 2, window=self.entry,
                                            anchor='w', width=self._cw - 10 - 24)
            self.entry.bind('<FocusIn>', self._on_focus_in, add='+')
            self.entry.bind('<FocusOut>', self._on_focus_out, add='+')
            super().bind('<Enter>', self._on_enter)
            super().bind('<Leave>', self._on_leave)
            super().bind('<Button-1>', self._on_click)
            super().bind('<Motion>', self._on_motion)
            super().bind('<Button-4>', lambda _e: self._bump(1))
            super().bind('<Button-5>', lambda _e: self._bump(-1))
            self._redraw()

        def _target_border(self):
            if self._focused:
                return INK
            if self._hover:
                return '#c9c9cc'
            return LINE

        def _animate_border(self):
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except Exception:
                    pass
                self._anim_job = None
            self._border_from = self._border_now
            self._border_to = self._target_border()
            self._border_start = time.time()
            self._border_step()

        def _border_step(self):
            t = (time.time() - self._border_start) / 0.14
            if t >= 1.0:
                self._border_now = self._border_to
                self._anim_job = None
            else:
                eased = 1.0 - (1.0 - t) ** 3
                self._border_now = _mix_color(self._border_from, self._border_to, eased)
                self._anim_job = self.after(16, self._border_step)
            self._redraw()

        def _redraw(self):
            try:
                self.delete('shape')
                w, h = self._cw, self._height
                fill = CARD if self._enabled else '#fafafa'
                _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, self._radius,
                            fill=fill, outline=self._border_now, width=1, tags='shape')
                x0 = w - 24
                self.create_line(x0, 6, x0, h - 6, fill='#ececee', width=1, tags='shape')
                ch = MUTED if self._enabled else '#d4d4d8'
                mid = h / 2.0
                self.create_line(w - 19, mid - 2, w - 13, mid - 8, w - 7, mid - 2,
                                 fill=ch, width=1.6, capstyle='round', joinstyle='round',
                                 tags='shape')
                self.create_line(w - 19, mid + 2, w - 13, mid + 8, w - 7, mid + 2,
                                 fill=ch, width=1.6, capstyle='round', joinstyle='round',
                                 tags='shape')
                self.tag_lower('shape')
            except Exception:
                pass

        def _on_motion(self, event):
            try:
                super().configure(cursor='hand2' if (self._enabled and event.x >= self._cw - 26) else 'xterm')
            except Exception:
                pass

        def _on_enter(self, _e=None):
            self._hover = True
            if self._enabled:
                self._animate_border()

        def _on_leave(self, _e=None):
            self._hover = False
            self._animate_border()

        def _on_focus_in(self, _e=None):
            self._focused = True
            self._animate_border()

        def _on_focus_out(self, _e=None):
            self._focused = False
            self._animate_border()

        def _on_click(self, event):
            if event.x >= self._cw - 26:
                self._bump(1 if event.y < self._height / 2.0 else -1)
            else:
                self.entry.focus_set()

        def _bump(self, delta):
            if not self._enabled:
                return
            try:
                cur = int(float(str(self._var.get()).strip() or 0))
            except Exception:
                cur = self._min
            try:
                val = max(self._min, min(self._max, int(cur) + int(delta)))
                self._var.set(str(val))
            except Exception:
                pass

        def configure(self, cnf=None, **kw):
            if isinstance(cnf, dict):
                kw = dict(cnf, **kw)
                cnf = None
            changed = False
            if 'state' in kw:
                self._enabled = str(kw.pop('state')) != 'disabled'
                try:
                    self.entry.configure(state='normal' if self._enabled else 'disabled')
                    super().configure(cursor='xterm' if self._enabled else 'arrow')
                except Exception:
                    pass
                changed = True
            if changed:
                self._redraw()
            if cnf is not None and not kw:
                return super().configure(cnf)
            if kw:
                return super().configure(**kw)
            if cnf is None:
                return None
            return super().configure()

        config = configure


    class RoundedComboEntry(RoundedEntry):
        """可输入的圆角组合框：右侧箭头展开常用值，也支持直接输入关键词。"""

        def __init__(self, parent, textvariable=None, values=(), width_chars=28,
                     font=None, height=32, radius=8):
            self._combo_var = textvariable
            self._values = [str(v) for v in values]
            self._callbacks = {}
            self._font = font or (UI_FONT, 9)
            self._reserve_right = 30
            super().__init__(parent, textvariable=textvariable, width_chars=width_chars,
                             font=font, height=height, radius=radius)
            self._fit_entry()
            self.entry.bind('<Return>', self._on_entry_return, add='+')
            self.entry.bind('<Down>', self._on_entry_down, add='+')
            self.entry.bind('<KeyRelease>', self._on_entry_key, add='+')
            super().bind('<Button-1>', self._on_canvas_click)
            super().bind('<Motion>', self._on_canvas_motion)
            self._redraw()

        def bind(self, sequence=None, func=None, add=None):
            if sequence in ('<<ComboboxSelected>>', '<Return>'):
                if func is not None:
                    self._callbacks.setdefault(sequence, []).append(func)
                return ''
            return super().bind(sequence, func, add)

        def _fit_entry(self):
            try:
                w = max(self._cw, self.winfo_width()) if self.winfo_width() > 1 else self._cw
                self.itemconfigure(self._cwin, width=max(10, w - 24 - self._reserve_right))
            except Exception:
                pass

        def _on_configure(self, event):
            super()._on_configure(event)
            self._fit_entry()

        def _redraw(self):
            super()._redraw()
            try:
                self.delete('chev')
                w = max(self._cw, self.winfo_width()) if self.winfo_width() > 1 else self._cw
                cy = self._h / 2.0
                self.create_line(w - 21, cy - 3, w - 15, cy + 3, w - 9, cy - 3,
                                 fill=MUTED, width=1.6, capstyle='round',
                                 joinstyle='round', tags='chev')
            except Exception:
                pass

        def _emit(self, sequence):
            event = type('Event', (), {'widget': self, 'x': 0, 'y': 0})()
            for fn in self._callbacks.get(sequence, []):
                try:
                    fn(event)
                except Exception:
                    pass

        def _on_entry_return(self, _event=None):
            self._emit('<Return>')

        def _on_entry_down(self, _event=None):
            self._open_menu()
            return 'break'

        def _on_entry_key(self, event):
            if getattr(event, 'keysym', '') in ('Down',):
                return 'break'
            return None

        def _on_canvas_motion(self, event):
            try:
                over = event.x >= self._cw - self._reserve_right
                super().configure(cursor='hand2' if over else 'xterm')
            except Exception:
                pass

        def _on_canvas_click(self, event):
            if event.x >= self._cw - self._reserve_right:
                self._open_menu()
            else:
                self.entry.focus_set()

        def _open_menu(self):
            try:
                self.entry.focus_set()
                menu = tk.Menu(self, tearoff=0, bg=CARD, fg=INK,
                               activebackground='#f4f4f5', activeforeground=INK,
                               bd=0, relief='flat', font=self._font)
                if not self._values:
                    menu.add_command(label='（暂无可选来源）', state='disabled')
                for value in self._values:
                    menu.add_command(label=value,
                                     command=lambda v=value: self._pick(v))
                self._popup = menu
                menu.tk_popup(self.winfo_rootx() + self._cw - 20,
                              self.winfo_rooty() + self._h + 2)
            except Exception:
                pass

        def _pick(self, value):
            try:
                if self._combo_var is not None:
                    self._combo_var.set(str(value))
            except Exception:
                pass
            self._emit('<<ComboboxSelected>>')

        def configure(self, cnf=None, **kw):
            if isinstance(cnf, dict):
                kw = dict(cnf, **kw)
                cnf = None
            if 'values' in kw:
                self._values = [str(v) for v in (kw.pop('values') or [])]
            if cnf is not None and not kw:
                return super().configure(cnf)
            if kw:
                return super().configure(**kw)
            return super().configure()

        config = configure


    class IndexTab(tk.Canvas):
        """仓库底部的分类索引贴：悬停轻浮、暖色描边过渡、按下位移。"""

        def __init__(self, parent, name, count, command, width=150, height=54):
            self._parent_bg = _parent_bg(parent)
            super().__init__(parent, width=width, height=height, bg=self._parent_bg,
                             highlightthickness=0, bd=0, cursor='hand2', takefocus=1)
            self._name = str(name)
            self._count = str(count)
            self._command = command
            self._cw = int(width)
            self._ch = int(height)
            self._hover = False
            self._pressed = False
            self._focused = False
            self._t = 0.0
            self._job = None
            self._from = 0.0
            self._to = 0.0
            self._start = 0.0
            self.bind('<Enter>', self._on_enter)
            self.bind('<Leave>', self._on_leave)
            self.bind('<ButtonPress-1>', self._on_press)
            self.bind('<ButtonRelease-1>', self._on_release)
            self.bind('<Return>', lambda _e: self.invoke())
            self.bind('<space>', lambda _e: self.invoke())
            self.bind('<FocusIn>', self._on_focus_in)
            self.bind('<FocusOut>', self._on_focus_out)
            self._draw()

        def _animate(self, target):
            if self._job is not None:
                try:
                    self.after_cancel(self._job)
                except Exception:
                    pass
                self._job = None
            if abs(target - self._t) < 0.001:
                return
            self._from = self._t
            self._to = target
            self._start = time.time()
            self._step()

        def _step(self):
            t = (time.time() - self._start) / 0.16
            if t >= 1.0:
                self._t = self._to
                self._job = None
            else:
                e = 1.0 - (1.0 - t) ** 3
                self._t = self._from + (self._to - self._from) * e
                self._job = self.after(16, self._step)
            self._draw()

        def _draw(self):
            try:
                self.delete('all')
                w, h = self._cw, self._ch
                off = 1 if self._pressed else 0
                fill = _mix_color(CARD, '#fff9ec', self._t)
                border = '#18181b' if self._focused else _mix_color(LINE, '#d9c08a', self._t)
                _round_rect(self, 0.5, 0.5 + off, w - 0.5, h - 0.5 + off, 14,
                            fill=fill, outline=border, width=1)
                self.create_text(w / 2.0, h / 2.0 - 7 + off, text=self._name,
                                 fill=INK if self._t > 0.15 else '#3f3f46',
                                 font=(UI_FONT, 10))
                self.create_text(w / 2.0, h - 14 + off, text=self._count,
                                 fill=MUTED, font=(UI_FONT, 8))
            except Exception:
                pass

        def _on_enter(self, _e=None):
            self._hover = True
            self._animate(1.0)

        def _on_leave(self, _e=None):
            self._hover = False
            self._pressed = False
            self._animate(0.0)

        def _on_press(self, _e=None):
            self._pressed = True
            self._draw()

        def _on_release(self, event):
            self._pressed = False
            inside = (0 <= event.x <= self._cw and 0 <= event.y <= self._ch)
            self._hover = bool(inside)
            self._draw()
            if inside:
                self.invoke()

        def _on_focus_in(self, _e=None):
            self._focused = True
            self._draw()

        def _on_focus_out(self, _e=None):
            self._focused = False
            self._draw()

        def invoke(self):
            if callable(self._command):
                return self._command()
            return None


    def make_page_tab(parent, active, command):
        canvas = tk.Canvas(parent, width=96, height=96, bg=BG,
                           highlightthickness=0, bd=0, cursor='hand2')
        canvas.place(x=0, y=0)
        canvas.tk.call('lower', canvas._w)
        radius = 76
        base_fill = '#fff1cf' if active else BG
        hover_fill = '#fff8e6' if active else '#efece2'
        edge_base = '#b99b55' if active else '#9e9e9e'
        state = {'hover': False, 't': 0.0, 'job': None,
                 'from': 0.0, 'to': 0.0, 'start': 0.0}

        def draw():
            canvas.delete('all')
            t = state['t']
            fill = _mix_color(base_fill, hover_fill, t)
            edge = _mix_color(edge_base, '#b99b55', t)
            canvas.create_arc(-radius, -radius, radius, radius, start=270,
                              extent=90, style='pieslice', fill=fill, outline='')
            dash = None if active else (5, 4)
            canvas.create_arc(-radius, -radius, radius, radius, start=270,
                              extent=90, style='arc', outline=edge,
                              width=2 if active else 1, dash=dash)
            if t > 0.01:
                canvas.create_arc(-radius + 4, -radius + 4, radius - 4,
                                  radius - 4, start=270, extent=90,
                                  style='arc', outline=_mix_color(BG, '#fff1cf', t * 0.55),
                                  width=1)

        def step():
            t = (time.time() - state['start']) / 0.16
            if t >= 1.0:
                state['t'] = state['to']
                state['job'] = None
            else:
                e = 1.0 - (1.0 - t) ** 3
                state['t'] = state['from'] + (state['to'] - state['from']) * e
                state['job'] = canvas.after(16, step)
            draw()

        def animate(target):
            if state['job'] is not None:
                try:
                    canvas.after_cancel(state['job'])
                except Exception:
                    pass
                state['job'] = None
            if abs(target - state['t']) < 0.001:
                return
            state['from'] = state['t']
            state['to'] = target
            state['start'] = time.time()
            step()

        def on_enter(_e=None):
            state['hover'] = True
            animate(1.0)

        def on_leave(_e=None):
            state['hover'] = False
            animate(0.0)

        def on_click(_e=None):
            command()

        canvas.bind('<Enter>', on_enter)
        canvas.bind('<Leave>', on_leave)
        canvas.bind('<Button-1>', on_click)
        draw()
        return canvas

    class App:
        def __init__(self, root):
            self.root = root
            self.settings = settings
            root.title(APP_TITLE)
            root.configure(bg=BG)
            self.store = Store(db_path)
            self.index = SearchIndex(self.store)
            _embed = settings.get('embed_model', 'bge-m3:latest')
            _e_kind, _e_model = task_model(settings, 'embed')
            if _e_kind == 'local' and _e_model:
                _embed = _e_model
            self.ollama = OllamaClient(
                chat_model=settings.get('ollama_model') or '',
                embed_model=_embed)
            self.semantic = SemanticIndex(self.store, self.ollama)
            self.preferred_ollama_model = settings.get('ollama_model') or ''

            try:
                root.geometry('1180x760')
            except tk.TclError:
                pass
            root.minsize(980, 620)
            try:
                tkfont.nametofont('TkDefaultFont').configure(family=UI_FONT, size=9)
            except Exception:
                pass
            try:
                self._setup_styles(ttk.Style())
            except tk.TclError:
                pass

            root.rowconfigure(0, weight=1)
            root.columnconfigure(0, weight=1)
            self.content = ttk.Frame(root)
            self.content.grid(row=0, column=0, sticky='nsew')
            self.content.rowconfigure(0, weight=1)
            self.content.columnconfigure(0, weight=1)

            self.ask = AskPage(self.content, self)
            self.warehouse = WarehousePage(self.content, self)
            self.library = LibraryPage(self.content, self)
            for page in (self.ask, self.warehouse, self.library):
                page.grid(row=0, column=0, sticky='nsew')


            bar = tk.Frame(root, bg=BG)
            bar.grid(row=1, column=0, sticky='ew', padx=22, pady=(0, 8))
            self.status_var = tk.StringVar(value='')
            tk.Label(bar, textvariable=self.status_var, bg=BG, fg=MUTED,
                     font=(UI_FONT, 9)).pack(side='left')

            self.current_page = None
            self._really_quit = False
            self._tray = None
            self._reminder_dialog = None
            self._video_queue = None
            self._reminded_ids = set()
            self._reminded_date = local_today()
            self._web_server = None
            self._web_url = ''
            self._remote_url = ''
            self._tunnel_proc = None
            self._tunnel_retries = 0
            self._sleep_timer = None
            self._sleep_at = None
            self.show_page('ask')
            root.after(800, self._start_web)
            root.after(1500, self.check_reminders)
            root.after(3000, self._resume_video_queue)
            root.after(30000, self._reminder_tick)
            self._schedule_daily_check()
            self._setup_tray()
            root.protocol('WM_DELETE_WINDOW', self.on_close)
            self.index.build_async()
            root.after(900, self.ask.refresh_models)

        def _setup_styles(self, style):
            try:
                style.theme_use('clam')
            except tk.TclError:
                pass
            style.configure('.', font=(UI_FONT, 10), background=BG, foreground=INK)
            style.configure('TFrame', background=BG)
            style.configure('TLabel', background=BG, foreground=INK)
            style.configure('TCheckbutton', background=BG, foreground=INK,
                            font=(UI_FONT, 9))
            style.map('TCheckbutton', background=[('active', BG)])
            style.configure('TRadiobutton', background=BG, foreground=INK,
                            font=(UI_FONT, 9))
            style.configure('TButton', padding=(10, 5), relief='flat', background=CARD,
                            foreground=INK, bordercolor=LINE, lightcolor=CARD,
                            darkcolor=CARD, focuscolor=BG)
            style.map('TButton',
                      background=[('active', '#f4f4f5'), ('pressed', '#e9e9ec'),
                                  ('disabled', '#fafafa')],
                      foreground=[('disabled', SUBTLE)],
                      bordercolor=[('focus', INK)])
            style.configure('TEntry', fieldbackground=CARD, foreground=INK,
                            bordercolor=LINE, lightcolor=CARD, darkcolor=CARD,
                            padding=6, insertcolor=INK)
            style.map('TEntry', bordercolor=[('focus', INK)],
                      lightcolor=[('focus', INK)], darkcolor=[('focus', INK)])
            style.configure('TCombobox', fieldbackground=CARD, background=CARD,
                            foreground=INK, arrowcolor=MUTED, bordercolor=LINE,
                            lightcolor=CARD, darkcolor=CARD, padding=(8, 5),
                            relief='flat', arrowsize=11)
            style.map('TCombobox',
                      fieldbackground=[('readonly', CARD), ('disabled', '#f4f4f5')],
                      foreground=[('readonly', INK), ('disabled', SUBTLE)],
                      selectbackground=[('readonly', CARD)],
                      selectforeground=[('readonly', INK)],
                      bordercolor=[('focus', INK), ('hover', '#c9c9cc')],
                      lightcolor=[('focus', INK)], darkcolor=[('focus', INK)],
                      background=[('readonly', CARD), ('active', '#f4f4f5')],
                      arrowcolor=[('disabled', SUBTLE), ('active', INK)])
            style.configure('TSpinbox', fieldbackground=CARD, background=CARD,
                            foreground=INK, arrowcolor=MUTED, bordercolor=LINE,
                            lightcolor=CARD, darkcolor=CARD, padding=(8, 5),
                            arrowsize=10, insertcolor=INK)
            style.map('TSpinbox',
                      fieldbackground=[('disabled', '#f4f4f5')],
                      foreground=[('disabled', SUBTLE)],
                      bordercolor=[('focus', INK)],
                      lightcolor=[('focus', INK)], darkcolor=[('focus', INK)],
                      background=[('active', '#f4f4f5')],
                      arrowcolor=[('disabled', '#d4d4d8'), ('active', INK)])
            style.configure('Treeview', background=CARD, fieldbackground=CARD,
                            foreground=INK, rowheight=34, borderwidth=0,
                            relief='flat', font=(UI_FONT, 10), padding=(8, 4))
            style.map('Treeview', background=[('selected', SELECT)],
                      foreground=[('selected', INK)])
            style.configure('Treeview.Heading', background=CARD, foreground=MUTED,
                            relief='flat', borderwidth=0, padding=(8, 8),
                            font=(UI_FONT, 9, 'bold'))
            style.map('Treeview.Heading', background=[('active', '#fafafa')],
                      foreground=[('active', INK)])
            for orient in ('Vertical', 'Horizontal'):
                style.configure(orient + '.TScrollbar', background='#d4d4d8',
                                troughcolor=CARD, bordercolor=CARD,
                                darkcolor='#d4d4d8', lightcolor='#d4d4d8',
                                arrowcolor=CARD, arrowsize=0, relief='flat',
                                borderwidth=0)
                style.map(orient + '.TScrollbar',
                          background=[('active', '#a1a1aa'), ('pressed', '#71717a')])

        def _resume_video_queue(self):
            """上次退出时队列里还有没跑完的视频：自动重开队列并接着分析。"""
            try:
                with open(os.path.join(HERE, '视频队列.json'), 'r',
                          encoding='utf-8') as fh:
                    data = json.load(fh)
            except Exception:
                return
            items = data.get('items') if isinstance(data, dict) else None
            if not isinstance(items, list):
                return
            paths = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                if it.get('state') != '等待':
                    continue
                path = str(it.get('path') or '')
                if path and os.path.isfile(path) and path not in paths:
                    paths.append(path)
            if not paths:
                return
            existing = getattr(self, '_video_queue', None)
            if existing is not None:
                try:
                    if existing.winfo_exists():
                        return
                except Exception:
                    pass
            s = self.settings
            try:
                self.set_status('恢复上次没跑完的视频分析队列：%d 条' % len(paths))
            except Exception:
                pass
            VideoQueueDialog(
                self,
                whisper_model=str(s.get('whisper_model') or 'small'),
                vision_model=str(s.get('vision_model') or 'qwen3-vl:8b-instruct'),
                with_vision=bool(s.get('video_with_vision', True)),
                split_points=bool(s.get('video_split', True)),
                keep_raw=bool(s.get('video_keep_raw', False)),
                export_subs=bool(s.get('video_subs', True)),
                bilingual=bool(s.get('video_bilingual', False)),
                initial_paths=paths,
                auto_start=True)

        def _start_web(self):
            if self._web_server is not None:
                return
            try:
                self._web_server, self._web_url = start_web_bridge(self)
                save_settings(self.settings)
                self.set_status('手机访问：%s' % self._web_url)
            except Exception as exc:
                self.set_status('手机访问未启动：%s' % exc)

        def show_web_info(self):
            self._start_web()
            if not self._web_url:
                messagebox.showerror(APP_TITLE, '手机访问服务没起来，检查端口是否被占用。')
                return
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(self._web_url)
            except tk.TclError:
                pass
            messagebox.showinfo(
                APP_TITLE,
                '手机和电脑连同一个 Wi-Fi，然后用手机浏览器打开：\n\n%s\n\n'
                '（地址已复制到剪贴板。首次打开 Windows 可能询问防火墙，请允许。）'
                % self._web_url)

        def _copy_web_url(self):
            self.show_web_info()

        def _start_tunnel(self):
            self._start_web()
            if not self._web_url:
                messagebox.showerror(APP_TITLE, '本地网页服务没起来，先检查端口。')
                return
            if self._remote_url:
                self._copy_remote_url()
                return
            if self._tunnel_proc is not None:
                self.set_status('远程隧道启动中，请稍等…')
                return
            exe = os.path.join(HERE, 'bin', 'cloudflared.exe')
            if not os.path.isfile(exe):
                exe = shutil.which('cloudflared')
            if not exe:
                messagebox.showerror(APP_TITLE, '没找到 cloudflared.exe（应在 bin 目录）。')
                return
            port = int(self.settings.get('web_port') or 8765)
            self.set_status('正在建立远程隧道…')
            try:
                proc = subprocess.Popen(
                    [exe, 'tunnel', '--url', 'http://127.0.0.1:%d' % port,
                     '--no-autoupdate'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW)
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '启动隧道失败：%s' % exc)
                return
            self._tunnel_proc = proc
            token = str(self.settings.get('web_token') or '')
            pattern = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com')

            def reader():
                found = False
                try:
                    assert proc.stderr is not None
                    # 持续读到进程结束：既抓地址，也避免 stderr 管道写满把隧道卡死
                    for raw in proc.stderr:
                        if found:
                            continue
                        line = raw.decode('utf-8', 'ignore')
                        match = pattern.search(line)
                        if match:
                            found = True
                            url = match.group(0) + '/?token=' + token
                            self.root.after(0, lambda u=url: self._remote_ready(u))
                except Exception:
                    pass
                finally:
                    def cleanup(ok=found):
                        self._tunnel_proc = None
                        self._remote_url = ''
                        if ok:
                            self.set_status('远程隧道已断开，再点「远程访问」可重新建立')
                        elif (not self._really_quit) and self._tunnel_retries < 2:
                            self._tunnel_retries += 1
                            self.set_status(
                                '远程隧道没建起来（第 %d 次尝试），60 秒后自动重试…'
                                % (self._tunnel_retries + 1))
                            try:
                                self.root.after(60000, self._start_tunnel)
                            except Exception:
                                pass
                        else:
                            self.set_status(
                                '远程隧道没能建立（可能被 Cloudflare 限流），稍后再试')
                    try:
                        self.root.after(0, cleanup)
                    except Exception:
                        pass
            threading.Thread(target=reader, daemon=True).start()

        def _remote_ready(self, url):
            self._tunnel_retries = 0
            self._remote_url = url
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(url)
            except tk.TclError:
                pass
            self.set_status('远程访问：%s' % url)
            try:
                if self._tray is not None:
                    self._tray.notify('远程访问已建立', '知识仓库')
            except Exception:
                pass
            messagebox.showinfo(
                APP_TITLE,
                '远程访问已建立，地址已复制：\n\n%s\n\n'
                '地址每次启动都会变；程序关闭后失效。' % url)

        def _copy_remote_url(self):
            if not self._remote_url:
                self._start_tunnel()
                return
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(self._remote_url)
            except tk.TclError:
                pass
            messagebox.showinfo(APP_TITLE, '远程地址已复制：\n\n%s' % self._remote_url)

        # ---------- 定时 / 延时休眠 ----------
        def schedule_sleep_after(self, minutes):
            try:
                minutes = int(round(float(minutes)))
            except (TypeError, ValueError):
                raise ValueError('分钟数要填数字')
            if minutes <= 0:
                raise ValueError('分钟数要大于 0')
            if minutes > 60 * 24 * 30:
                raise ValueError('最多 30 天')
            self._cancel_sleep_plan(quiet=True)
            self._sleep_at = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
            self._sleep_timer = self.root.after(minutes * 60000, self._sleep_fire)
            text = '已安排：%d 分钟后（%s）休眠' % (
                minutes, self._sleep_at.strftime('%H:%M'))
            self.set_status(text)
            self._notify_tray('休眠计划', text)

        def schedule_sleep_at(self, hhmm):
            text = (hhmm or '').strip().replace('：', ':')
            match = re.match(r'^(\d{1,2}):(\d{2})$', text)
            if not match:
                raise ValueError('时间格式应为 HH:MM')
            hour, minute = int(match.group(1)), int(match.group(2))
            if hour > 23 or minute > 59:
                raise ValueError('时间超出范围')
            now = datetime.datetime.now()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += datetime.timedelta(days=1)
            self._cancel_sleep_plan(quiet=True)
            self._sleep_at = target
            seconds = max(1, int((target - now).total_seconds()))
            self._sleep_timer = self.root.after(seconds * 1000, self._sleep_fire)
            text = '已安排：%s 休眠' % target.strftime('%m-%d %H:%M')
            self.set_status(text)
            self._notify_tray('休眠计划', text)

        def _cancel_sleep_plan(self, quiet=False):
            if self._sleep_timer is not None:
                try:
                    self.root.after_cancel(self._sleep_timer)
                except Exception:
                    pass
            self._sleep_timer = None
            self._sleep_at = None
            if not quiet:
                self.set_status('已取消休眠计划')
                self._notify_tray('休眠计划', '已取消')

        def _sleep_fire(self):
            self._sleep_timer = None
            self._sleep_at = None
            self.set_status('正在进入睡眠…')
            self._notify_tray('休眠计划', '即将进入睡眠')
            try:
                self.root.after(900, self._system_sleep)
            except tk.TclError:
                pass

        def sleep_now(self):
            self._cancel_sleep_plan(quiet=True)
            self._sleep_fire()

        def _system_sleep(self):
            try:
                if os.name == 'nt':
                    import ctypes
                    func = ctypes.windll.powrprof.SetSuspendState
                    func.argtypes = [ctypes.c_ubyte] * 3
                    func.restype = ctypes.c_ubyte
                    if not func(0, 0, 0):
                        raise OSError('系统拒绝了睡眠请求')
                else:
                    subprocess.Popen(['systemctl', 'suspend'])
                self.set_status('电脑已进入睡眠，唤醒后本程序继续运行')
            except Exception as exc:
                self.set_status('休眠失败：%s' % exc)
                try:
                    messagebox.showerror(APP_TITLE, '睡眠失败：%s' % exc)
                except Exception:
                    pass

        def _notify_tray(self, title, text):
            try:
                if self._tray is not None:
                    self._tray.notify(text, title)
            except Exception:
                pass

        def _setup_tray(self):
            try:
                import pystray
                from PIL import Image, ImageDraw
            except Exception:
                return
            if not hasattr(self, '_show_evt'):
                self._show_evt = threading.Event()
            try:
                image = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
                draw = ImageDraw.Draw(image)
                draw.ellipse((4, 4, 60, 60), fill=(26, 115, 232, 255))
                draw.pieslice((8, 8, 56, 56), 270, 360,
                              fill=(255, 255, 255, 235))
                menu = pystray.Menu(
                    pystray.MenuItem('打开知识仓库',
                                     lambda: self._show_evt.set(),
                                     default=True),
                    pystray.MenuItem('随手记',
                                     lambda: self.root.after(0, self._tray_note)),
                    pystray.MenuItem('查看提醒',
                                     lambda: self.root.after(
                                         0, lambda: ReminderDialog(
                                             self, show_all=True))),
                    pystray.MenuItem('检查过时信息…',
                                     lambda: self.root.after(
                                         0, lambda: ConflictDialog(self))),
                    pystray.MenuItem('手机访问（复制地址）',
                                     lambda: self.root.after(0, self._copy_web_url)),
                    pystray.MenuItem('远程访问（临时隧道）',
                                     lambda: self.root.after(0, self._start_tunnel)),
                    pystray.MenuItem('延时休眠', pystray.Menu(
                        pystray.MenuItem(
                            '15 分钟',
                            lambda: self.root.after(
                                0, lambda: self.schedule_sleep_after(15))),
                        pystray.MenuItem(
                            '30 分钟',
                            lambda: self.root.after(
                                0, lambda: self.schedule_sleep_after(30))),
                        pystray.MenuItem(
                            '60 分钟',
                            lambda: self.root.after(
                                0, lambda: self.schedule_sleep_after(60))),
                        pystray.MenuItem(
                            '120 分钟',
                            lambda: self.root.after(
                                0, lambda: self.schedule_sleep_after(120))),
                    )),
                    pystray.MenuItem('定时休眠…',
                                     lambda: self.root.after(
                                         0, lambda: SleepDialog(self))),
                    pystray.MenuItem('取消休眠计划',
                                     lambda: self.root.after(
                                         0, lambda: self._cancel_sleep_plan())),
                    pystray.MenuItem('退出',
                                     lambda: self.root.after(0, self._quit)),
                )
                self._tray = pystray.Icon('知识仓库', image, '知识仓库', menu)
                self._tray.run_detached()
                self.root.after(300, self._poll_show)
            except Exception:
                self._tray = None

        def _show_window(self):
            try:
                self.root.deiconify()
                try:
                    self.root.state('normal')
                except tk.TclError:
                    pass
                self.root.lift()
                self.root.focus_force()
                self.root.attributes('-topmost', True)
                self.root.after(
                    300, lambda: self._safe_topmost_off(self.root))
                self.root.after(800, self.check_reminders)
            except tk.TclError:
                pass

        def _safe_topmost_off(self, win):
            try:
                if win.winfo_exists():
                    win.attributes('-topmost', False)
            except tk.TclError:
                pass

        def _poll_show(self):
            try:
                if self._show_evt.is_set():
                    self._show_evt.clear()
                    self._show_window()
            except Exception:
                pass
            try:
                self.root.after(300, self._poll_show)
            except Exception:
                pass

        def _tray_note(self):
            QuickNoteDialog(self)

        def _schedule_daily_check(self):
            now = datetime.datetime.now()
            next_run = (now + datetime.timedelta(days=1)).replace(
                hour=0, minute=5, second=0, microsecond=0)
            delay = int((next_run - now).total_seconds() * 1000)
            try:
                self.root.after(max(60000, delay), self._daily_check)
            except tk.TclError:
                pass

        def _daily_check(self):
            self.check_reminders()
            self._schedule_daily_check()

        def check_reminders(self, force=False):
            if self._reminder_dialog is not None:
                try:
                    if self._reminder_dialog.winfo_exists():
                        return
                except Exception:
                    pass
                self._reminder_dialog = None
            try:
                due = due_reminders(self.store)
            except Exception:
                return
            reminded_map = self.settings.get('reminded_map')
            if not isinstance(reminded_map, dict):
                reminded_map = {}
            try:
                current = {str(entry['item']['id']): entry['date']
                           for entry in all_reminders(self.store)}
            except Exception:
                current = {}
            pruned = {key: value for key, value in reminded_map.items()
                      if current.get(key) == value}
            changed = len(pruned) != len(reminded_map)
            reminded_map = pruned
            now_dt = datetime.datetime.now()
            fresh = []
            for entry in due:
                key = str(entry['item']['id'])
                raw = entry['date']
                if reminded_map.get(key) == raw:
                    continue
                try:
                    if len(raw) > 10:
                        due_dt = datetime.datetime.strptime(raw, '%Y-%m-%d %H:%M')
                    else:
                        due_dt = datetime.datetime.strptime(raw, '%Y-%m-%d')
                except ValueError:
                    due_dt = now_dt
                if (now_dt - due_dt).total_seconds() > 48 * 3600:
                    reminded_map[key] = raw
                    changed = True
                    continue
                fresh.append(entry)
            if changed:
                self.settings['reminded_map'] = reminded_map
                save_settings(self.settings)
            if not fresh:
                return
            hidden = False
            try:
                hidden = self.root.state() == 'withdrawn'
            except Exception:
                hidden = False
            if hidden:
                now_ts = time.time()
                if now_ts - getattr(self, '_last_tray_notify', 0) > 600:
                    self._last_tray_notify = now_ts
                    try:
                        if self._tray is not None:
                            self._tray.notify(
                                '%d 条到期提醒，点托盘图标查看' % len(fresh),
                                '知识仓库')
                    except Exception:
                        pass
                return
            for entry in fresh:
                reminded_map[str(entry['item']['id'])] = entry['date']
            self.settings['reminded_map'] = reminded_map
            save_settings(self.settings)
            self._reminded_ids.update(entry['item']['id'] for entry in fresh)
            try:
                if self._tray is not None:
                    self._tray.notify('%d 条到期提醒' % len(fresh), '知识仓库')
            except Exception:
                pass
            dialog = ReminderDialog(self, fresh)
            self._reminder_dialog = dialog
            dialog.bind('<Destroy>',
                        lambda _e: setattr(self, '_reminder_dialog', None),
                        add='+')

        def _reminder_tick(self):
            try:
                self.check_reminders()
            except Exception:
                pass
            try:
                self.root.after(30000, self._reminder_tick)
            except tk.TclError:
                pass

        def show_page(self, name):
            page = {'ask': self.ask, 'warehouse': self.warehouse,
                    'library': self.library}.get(name, self.ask)
            page.tkraise()
            self.current_page = name
            if name == 'warehouse':
                self.warehouse.refresh_categories()
            if name == 'ask':
                try:
                    self.ask.focus_input()
                except Exception:
                    pass

        def show_library(self, loader, title):
            self.library.load(loader, title)
            self.show_page('library')

        def open_category(self, category_id, inbox, label):
            def loader():
                return self.store.list_items(category_id=category_id, inbox=inbox)
            self.show_library(loader, label)

        def open_editor(self, item_id=None):
            EditDialog(self, item_id)

        def set_status(self, text):
            self.status_var.set(text)

        def after_change(self, message=None):
            self.index.mark_dirty()
            self.semantic.mark_dirty()
            self.root.after(1200, self.index.build_async)
            try:
                self.warehouse.refresh_categories()
            except Exception:
                pass
            try:
                if self.current_page == 'library':
                    self.library.reload()
            except Exception:
                pass
            if message:
                self.set_status(message)

        def on_close(self):
            if self._tray is not None and not self._really_quit:
                try:
                    self.root.withdraw()
                except tk.TclError:
                    pass
                return
            self._quit()

        def _quit(self):
            self._really_quit = True
            try:
                self.settings['ollama_model'] = self.preferred_ollama_model
                save_settings(self.settings)
            except Exception:
                pass
            try:
                if self._tunnel_proc is not None:
                    self._tunnel_proc.terminate()
            except Exception:
                pass
            try:
                if self._web_server is not None:
                    self._web_server.shutdown()
            except Exception:
                pass
            try:
                if self._tray is not None:
                    self._tray.stop()
            except Exception:
                pass
            try:
                self.root.destroy()
            except tk.TclError:
                pass
    class AskPage(ttk.Frame):
        def __init__(self, parent, app):
            super().__init__(parent)
            self.app = app
            self._busy = False
            self._build()

        def focus_input(self):
            self.input_text.focus_set()

        def _build(self):
            self.columnconfigure(0, weight=1)
            self.rowconfigure(2, weight=1)

            _api0 = ai_config(self.app.settings)
            self.online_var = tk.BooleanVar(value=bool(_api0))
            self.online_check = ToggleCheck(
                self, '是否联网', self.online_var,
                font=(UI_FONT, 9), command=self._on_online_toggle)
            self.online_check.place(relx=1.0, x=-26, y=16, anchor='ne')
            link_font = (UI_FONT, 9)
            self.api_link = RoundedButton(
                self, 'API 设置', command=lambda: ApiDialog(self.app),
                kind='ghost', height=28, padx=10, font=link_font)
            self.api_link.place(relx=1.0, x=-26, y=48, anchor='ne')
            self.assign_link = RoundedButton(
                self, '模型分配', command=lambda: ModelAssignDialog(self.app),
                kind='ghost', height=28, padx=10, font=link_font)
            self.assign_link.place(relx=1.0, x=-26, y=76, anchor='ne')
            self.web_link = RoundedButton(
                self, '手机访问', command=lambda: self.app.show_web_info(),
                kind='ghost', height=28, padx=10, font=link_font)
            self.web_link.place(relx=1.0, x=-26, y=104, anchor='ne')
            self.remote_link = RoundedButton(
                self, '远程访问', command=lambda: self.app._start_tunnel(),
                kind='ghost', height=28, padx=10, font=link_font)
            self.remote_link.place(relx=1.0, x=-26, y=132, anchor='ne')
            self.sleep_link = RoundedButton(
                self, '休眠', command=lambda: SleepDialog(self.app),
                kind='ghost', height=28, padx=10, font=link_font)
            self.sleep_link.place(relx=1.0, x=-26, y=160, anchor='ne')

            body = tk.Frame(self, bg=BG)
            body.grid(row=1, column=0, sticky='nsew', padx=90, pady=(34, 0))
            body.columnconfigure(0, weight=1)

            self.input_box = RoundedPanel(body, padx=1, pady=1, radius=14, height=150)
            self.input_box.grid(row=0, column=0, sticky='ew')
            inner = self.input_box.body
            inner.rowconfigure(0, weight=1)
            inner.columnconfigure(0, weight=1)
            self.input_text = tk.Text(
                inner, height=5, width=1, wrap='word', bd=0, highlightthickness=0,
                bg=CARD, fg=INK, insertbackground=INK,
                selectbackground=INK, selectforeground='#ffffff',
                font=(UI_FONT, 15), padx=18, pady=14, spacing1=2, spacing3=2)
            self.input_text.grid(row=0, column=0, sticky='nsew')
            self.input_text.bind('<Return>', self._on_return)
            self.input_text.bind('<Control-Return>', self._on_ctrl_return)
            self.input_text.bind('<FocusIn>', lambda _e: self.input_box.set_border(INK), add='+')
            self.input_text.bind('<FocusOut>', lambda _e: self.input_box.set_border(LINE), add='+')
            inner.bind('<Enter>', lambda _e: self.input_box.set_border('#c9c9cc'), add='+')
            inner.bind('<Leave>', lambda _e: self.input_box.set_border(
                INK if self.input_text.focus_get() else LINE), add='+')

            divider = tk.Frame(inner, width=1, bg=LINE)
            divider.grid(row=0, column=1, sticky='ns', pady=14)

            side = tk.Frame(inner, bg=CARD)
            side.grid(row=0, column=2, sticky='ns', padx=(14, 16), pady=12)
            tk.Label(side, text='模型选择', bg=CARD, fg=MUTED,
                     font=(UI_FONT, 9)).pack(anchor='w')
            _api0 = ai_config(self.app.settings)
            _api_label0 = ('API · %s（云端）' % _api0['model']) if _api0 else ''
            self.model_var = tk.StringVar(
                value=_api_label0 or self.app.ollama.chat_model or '检测模型…')
            _init_values = ((_api_label0,) if _api_label0 else ()) + (
                (self.app.ollama.chat_model,) if self.app.ollama.chat_model else ())
            self.model_box = RoundedSelect(
                side, self.model_var, values=_init_values or ('检测模型…',),
                width_chars=18, font=(UI_FONT, 9))
            self.model_box.pack(pady=(5, 0))
            self.model_box.bind('<<ComboboxSelected>>', self._on_model_change)

            hint_row = tk.Frame(body, bg=BG)
            hint_row.grid(row=1, column=0, sticky='ew', pady=(8, 0))
            tk.Label(hint_row, text='Enter 提问　·　Shift+Enter 换行', bg=BG, fg=SUBTLE,
                     font=(UI_FONT, 9)).pack(side='left')
            RoundedButton(hint_row, '＋ 随手记',
                          command=lambda: QuickNoteDialog(self.app),
                          kind='ghost', height=30, padx=10,
                          font=(UI_FONT, 9)).pack(side='right')
            RoundedButton(hint_row, '问答历史',
                          command=lambda: AskHistoryDialog(self.app),
                          kind='ghost', height=30, padx=10,
                          font=(UI_FONT, 9)).pack(side='right', padx=(0, 6))

            self.answer_box = RoundedPanel(self, padx=1, pady=1, radius=14, height=300)
            self.answer_box.grid(row=2, column=0, sticky='nsew', padx=90, pady=(22, 0))
            ans_body = self.answer_box.body
            ans_body.rowconfigure(0, weight=1)
            ans_body.columnconfigure(0, weight=1)
            self.answer_text = tk.Text(
                ans_body, width=1, height=6, wrap='word', state='disabled', bd=0,
                highlightthickness=0, bg=CARD, fg=INK,
                selectbackground='#e4e4e7', selectforeground=INK,
                font=(UI_FONT, 11), padx=20, pady=16, spacing1=2, spacing3=2)
            self.answer_text.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(ans_body, orient='vertical',
                                   command=self.answer_text.yview)
            self.answer_text.configure(yscrollcommand=scroll.set)
            scroll.grid(row=0, column=1, sticky='ns')
            at = self.answer_text
            at.tag_configure('meta', foreground=MUTED, spacing1=2)
            at.tag_configure('hint', foreground=SUBTLE)
            at.tag_configure('md_bold', font=(UI_FONT, 11, 'bold'), foreground=INK)
            at.tag_configure('md_h1', font=(UI_FONT, 15, 'bold'), foreground=INK,
                             spacing1=8, spacing3=4)
            at.tag_configure('md_h2', font=(UI_FONT, 13, 'bold'), foreground=INK,
                             spacing1=8, spacing3=3)
            at.tag_configure('md_h3', font=(UI_FONT, 12, 'bold'), foreground=INK,
                             spacing1=6, spacing3=2)
            at.tag_configure('md_code', font=('Consolas', 10), background='#f4f4f5',
                             lmargin1=12, lmargin2=12)
            at.tag_configure('md_inline_code', font=('Consolas', 10),
                             background='#f4f4f5', foreground='#be185d')
            at.tag_configure('md_cite', foreground=ACCENT,
                             font=(UI_FONT, 10, 'bold'))
            at.tag_configure('md_bullet', foreground=ACCENT,
                             font=(UI_FONT, 11, 'bold'))
            at.tag_configure('md_rule', foreground=LINE)
            at.tag_configure('md_quote', foreground='#52525b',
                             lmargin1=16, lmargin2=16)
            at.tag_configure('section_title', font=(UI_FONT, 10, 'bold'),
                             foreground='#52525b', spacing1=12, spacing3=4)
            at.tag_configure('ref_num', font=(UI_FONT, 10, 'bold'),
                             foreground=ACCENT)
            at.tag_configure('ref_title', font=(UI_FONT, 10), foreground='#27272a')
            at.tag_configure('ref_meta', font=(UI_FONT, 9), foreground=MUTED,
                             lmargin1=16, lmargin2=16, spacing3=3)
            self._show_answer('提问后，回答会显示在这里。\n\n没有本地 Ollama？点右上角「API 设置」选一个服务商填上 API Key，就能直接用云端模型。', placeholder=True)

            self.status_var = tk.StringVar(value='')
            tk.Label(self, textvariable=self.status_var, bg=BG, fg=MUTED,
                     font=(UI_FONT, 9)).grid(row=3, column=0, sticky='w',
                                             padx=92, pady=(8, 12))
            make_page_tab(self, False, lambda: self.app.show_page('warehouse'))

        def _on_return(self, event):
            if event.state & 0x0001:
                return None
            self.submit()
            return 'break'

        def _on_ctrl_return(self, _event):
            self.submit()
            return 'break'

        def _show_answer(self, text, sources=None, placeholder=False, reminders=None,
                         understanding=None):
            widget = self.answer_text
            widget.configure(state='normal')
            widget.delete('1.0', 'end')
            if placeholder:
                widget.insert('1.0', text, ('hint',))
            else:
                insert_markdown(widget, text)
            if reminders:
                widget.insert('end', '\n──── 相关随记 ────\n', ('section_title',))
                for item in reminders[:3]:
                    snippet = (item.get('snippet') or item.get('content') or '').strip()
                    widget.insert('end', '· %s　%s\n  %s\n' % (
                        (item.get('updated_at') or '')[:10],
                        item.get('title') or '未命名', snippet[:90]), ('meta',))
            note = describe_understanding(understanding)
            if note:
                widget.insert('end', '\n──── 检索理解 ────\n' + note + '\n', ('meta',))
            if sources:
                try:
                    attach_provenance(self.app.store,
                                      [it for it in sources if not it.get('is_web')])
                except Exception:
                    pass
                widget.insert('end', '\n' + '─' * 44 + '\n', ('md_rule',))
                widget.insert('end', '引用依据\n', ('section_title',))
                for index, item in enumerate(sources[:10], 1):
                    marks = ''
                    if item.get('is_web'):
                        marks += '（联网搜索）'
                    else:
                        if DIARY_TAG in (item.get('tags_text') or ''):
                            marks += '（日记）'
                        if is_stale(tags_of_row(item)):
                            marks += '（已过时）'
                        if item.get('via') in ('链接', '激活扩散'):
                            marks += '（关联扩展）'
                    widget.insert('end', '【%d】' % index, ('ref_num',))
                    widget.insert('end', '%s%s\n' % (
                        item.get('title') or '未命名', marks), ('ref_title',))
                    extra = [item.get('category_name') or '收件箱']
                    if item.get('is_web'):
                        if item.get('source'):
                            extra.append(str(item.get('source')))
                    elif item.get('prov_code'):
                        prov = provenance_display(item, ref_width=64)
                        if prov:
                            extra.append(prov)
                    elif item.get('source'):
                        src = pretty_source(item.get('source'), 64)
                        if src:
                            extra.append(src)
                    widget.insert('end', '　　' + '　·　'.join(extra) + '\n',
                                  ('ref_meta',))
            widget.configure(state='disabled')
            widget.see('1.0')

        def _on_online_toggle(self):
            """勾选/取消「是否联网」时，同步模型下拉框的显示。"""
            if self.online_var.get():
                cfg = ai_config(self.app.settings)
                if not cfg:
                    self.online_var.set(False)
                    self.status_var.set('还没配置云端 API：点右上角「API 设置」选服务商并填 Key 即可。')
                    return
                self.model_var.set('API · %s（云端）' % cfg['model'])
                self.status_var.set('已切到云端 API（%s）' % cfg['model'])
            else:
                local = self.app.ollama.chat_model or self.app.preferred_ollama_model
                if local:
                    self.model_var.set(local)
                    self.status_var.set('已切到本地 Ollama：%s' % local)
                else:
                    self.status_var.set('已取消云端 API；本地没有可用 Ollama 模型，可在「模型分配」里指定各环节模型。')

        def _on_model_change(self, _event=None):
            model = self.model_var.get().strip()
            if not model:
                return
            if model.startswith('API ·'):
                try:
                    self.online_var.set(True)
                except Exception:
                    pass
                self.status_var.set('已选云端 API：提问会走云端模型')
                return
            try:
                self.online_var.set(False)
            except Exception:
                pass
            self.app.ollama.chat_model = model
            self.app.preferred_ollama_model = model
            self.app.settings['ollama_model'] = model
            save_settings(self.app.settings)
            self.status_var.set('已选本地模型：%s' % model)

        def refresh_models(self):
            def work():
                try:
                    names = self.app.ollama.ensure()
                    error = None
                except Exception as exc:
                    names, error = [], str(exc)
                self.app.root.after(0, lambda: self.on_models(names, error))
            threading.Thread(target=work, daemon=True).start()

        def on_models(self, names, error=None):
            names = list(names or [])
            values = [n for n in names
                      if not any(k in n.lower() for k in ('bge', 'embed', 'nomic'))] or list(names)
            api_cfg = ai_config(self.app.settings)
            api_label = ''
            if api_cfg:
                api_label = 'API · %s（云端）' % api_cfg['model']
                values = [api_label] + list(values)
            self.model_box.configure(values=values)
            current = self.model_var.get().strip()
            if api_label and (not names or self.online_var.get()):
                self.model_var.set(api_label)
                if not names:
                    try:
                        self.online_var.set(True)
                    except Exception:
                        pass
                    self.status_var.set('未检测到本地 Ollama，使用云端 API（%s）' % api_cfg['model'])
                else:
                    self.status_var.set('默认使用云端 API（%s）；取消「是否联网」则改用本地 Ollama' % api_cfg['model'])
                return
            if not values:
                self.status_var.set('未检测到本地模型；点右上角「API 设置」选服务商并填 API Key 即可用云端模型。')
                return
            local_values = [v for v in values if not v.startswith('API ·')]
            preferred = self.app.preferred_ollama_model
            note = ''
            if current and current in local_values:
                chosen = current
            elif preferred in local_values:
                chosen = preferred
            elif local_values:
                chosen = next((n for n in local_values if 'qwen3.5' in n.lower()), local_values[0])
                note = ('（%s 未安装，暂用 %s）' % (preferred, chosen)) if preferred else ''
            else:
                return
            self.model_var.set(chosen)
            self.app.ollama.chat_model = chosen
            if note:
                self.status_var.set('本地模型' + note)

        def submit(self):
            if self._busy:
                return
            question = self.input_text.get('1.0', 'end-1c').strip()
            if not question:
                return
            quick = smalltalk_reply(question)
            if quick:
                self._show_answer(quick)
                self.status_var.set('直接回复（寒暄，不检索资料）')
                try:
                    self.app.store.save_question(question, quick, [])
                except Exception:
                    pass
                return
            self._busy = True
            online = self.online_var.get()
            self._show_answer('正在理解问题…', placeholder=True)
            self.status_var.set('理解问题中…')

            def progress(text):
                self.app.root.after(0, lambda: self.status_var.set('检索：' + text))

            def work():
                names = None
                ollama_error = ''
                try:
                    names = self.app.ollama.ensure()
                    self.app.root.after(0, lambda: self.on_models(names))
                except Exception as exc:
                    ollama_error = str(exc)
                    self.app.root.after(0, lambda: self.status_var.set(
                        'Ollama 未连接：改用词法检索'))
                try:
                    started = time.time()
                    # 提交时先让模型过一遍：寒暄判断 + 情景/根本问题分析 + 检索提醒词
                    # 预审模型：模型分配里单独选了就用选的；没选则跟随问答当前模型
                    s = self.app.settings
                    u_kind, u_model = task_model(s, 'understand')
                    u_cfg = None
                    u_local = None
                    if u_kind == 'local' and u_model and names:
                        u_local = u_model
                    elif u_kind == 'api' and u_model:
                        u_cfg = api_config_with_model(ai_config(s), u_model)
                    if not u_local and not u_cfg:
                        u_cfg = ai_config(s) if online else None
                        u_kind = ''
                    u_label = ('云端 API · %s' % u_cfg['model'] if u_cfg
                               else (u_local or '本地模型'))
                    understanding = {'smalltalk': '', 'scene': '', 'root': '', 'hints': []}
                    if names or u_cfg:
                        self.app.root.after(0, lambda _t=u_label: self.status_var.set(
                            '理解问题（%s）…' % _t))
                        understanding = understand_query(
                            question, self.app.ollama, u_cfg, model=u_local)
                    if understanding.get('smalltalk'):
                        reply = understanding['smalltalk']
                        try:
                            self.app.store.save_question(question, reply, [])
                        except Exception:
                            pass
                        elapsed = time.time() - started
                        self.app.root.after(0, lambda: self._direct_reply(reply, elapsed))
                        return
                    # 如果用户是在明确要求“X 天后提醒我做 Y”，直接创建一条带提醒的待办
                    rem_req = None
                    try:
                        rem_req = parse_reminder_request(question, understanding)
                    except Exception:
                        rem_req = None
                    if rem_req:
                        rem_id = None
                        created_ok = False
                        try:
                            rem_tags = [now_text()[:10], REMINDER_PREFIX + rem_req['time']]
                            rem_id, created_ok = self.app.store.add_item(
                                rem_req['title'], rem_req['content'], None,
                                rem_tags, source='问答提醒')
                        except Exception:
                            rem_id = None
                        if rem_id:
                            try:
                                self.app.store.save_question(
                                    question, '已创建提醒：%s（%s）' % (
                                        rem_req['title'], rem_req['time']), [])
                            except Exception:
                                pass
                            elapsed = time.time() - started
                            self.app.root.after(0, lambda: self.app.after_change())
                            self.app.root.after(
                                0, lambda _r=rem_req, _c=created_ok, _e=elapsed:
                                self._reminder_reply(_r, _c, _e))
                            return
                    retrieve_query = build_retrieval_query(question, understanding)
                    hint_context = describe_understanding(understanding)
                    # 重排模型：单独分配了就按分配的来；没分配则云端模式走云端 API、本地模式走当前 Ollama 模型
                    r_kind, r_model = task_model(s, 'rerank')
                    rerank_fn = None
                    api_cfg_now = ai_config(s) if online else None
                    if r_kind == 'local' and r_model:
                        rerank_fn = (lambda q, sl, max_candidates=10, context='', _m=r_model:
                                     self.app.ollama.rerank(
                                         q, sl, max_candidates=max_candidates,
                                         context=context, model=_m))
                    elif r_kind == 'api' and r_model:
                        r_cfg = api_config_with_model(ai_config(s), r_model)
                        if r_cfg:
                            rerank_fn = (lambda q, sl, max_candidates=10, context='', _c=r_cfg:
                                         api_rerank(_c, q, sl,
                                                    max_candidates=max_candidates,
                                                    context=context))
                    elif not r_kind and api_cfg_now:
                        # 没单独分配 + 用云端 API 回答：重排也走云端模型（没装 Ollama 也能用）
                        rerank_fn = (lambda q, sl, max_candidates=10, context='', _c=api_cfg_now:
                                     api_rerank(_c, q, sl,
                                                max_candidates=max_candidates,
                                                context=context))
                    if names or rerank_fn is not None:
                        if names:
                            missing = self.app.semantic.missing_count()
                            if missing:
                                self.app.root.after(0, lambda: self.status_var.set(
                                    '补语义索引 %d 条…' % missing))
                                self.app.semantic.build_missing(
                                    progress=lambda done, total: self.app.root.after(
                                        0, lambda d=done, t=total: self.status_var.set(
                                            '语义索引 %d/%d' % (d, t))))
                        results, meta = local_retrieve(
                            self.app.store, self.app.index,
                            self.app.semantic if names else None,
                            self.app.ollama if names else None,
                            retrieve_query, progress=progress,
                            hint_context=hint_context, rerank_fn=rerank_fn)
                    else:
                        hits = self.app.index.search(retrieve_query, top_k=8)
                        results = hits
                        meta = {'lexical': len(hits), 'semantic': 0, 'reranked': False}
                    meta['understanding'] = understanding
                    if not results:
                        try:
                            record_knowledge_gap(question)
                        except Exception:
                            pass
                    # 联网搜索：优先参考已有资料，同时用搜索补充网络资料
                    web_results = []
                    try:
                        provider_now, _ = search_settings(self.app.settings)
                        if provider_now != 'off':
                            self.app.root.after(0, lambda: self.status_var.set('联网搜索中…'))
                            hits_web = web_search(retrieve_query or question, limit=4,
                                                  settings=self.app.settings)
                            web_results = make_web_items(hits_web, limit=4)
                    except Exception as exc:
                        meta['web_error'] = str(exc)[:120]
                    meta['web'] = len(web_results)
                    # 模型看到的资料：有联网结果时 本地前 4 条 + 网络前 3 条（保证联网结果进得了上下文）
                    if web_results:
                        local_for_ctx = list(results[:4])
                        web_for_ctx = list(web_results[:3])
                    else:
                        local_for_ctx = list(results)
                        web_for_ctx = []
                    ctx_results = local_for_ctx + web_for_ctx
                    # 自动上下文：把同主题的随记（日记）也带进回答资料（最多补 2 条）
                    try:
                        seen_ctx = {r['id'] for r in ctx_results}
                        for hit in self.app.index.search(retrieve_query, top_k=5,
                                                         tag=DIARY_TAG):
                            if hit['id'] in seen_ctx:
                                continue
                            hit = dict(hit)
                            hit['via'] = '随记上下文'
                            ctx_results.append(hit)
                            seen_ctx.add(hit['id'])
                            if len(ctx_results) >= len(local_for_ctx) + len(web_for_ctx) + 2:
                                break
                    except Exception:
                        pass
                    if online:
                        config = ai_config(self.app.settings)
                        if not config:
                            raise RuntimeError(
                                '没有配置云端 API。点右上角「API 设置」，'
                                '填入接口地址、Key 和模型名。')
                        self.app.root.after(0, lambda: self.status_var.set(
                            '云端 API 回答中（%s）…' % config['model']))
                        limit_items = 9 if web_results else 7
                        answer = ai_answer(question, ctx_results, config,
                                           max_items=min(limit_items, len(ctx_results)))
                    else:
                        if not names:
                            raise RuntimeError(
                                '本地 Ollama 没连上，没法本地回答。\n'
                                '可以勾选「是否联网」改用 API，或先启动 Ollama。\n'
                                '（%s）' % ollama_error[:100])
                        self.app.root.after(0, lambda: self.status_var.set(
                            '本地模型回答中（%s）…' % self.app.ollama.chat_model))
                        limit_items = 9 if web_results else 6
                        answer = self.app.ollama.answer(
                            question, ctx_results, max_items=min(limit_items, len(ctx_results)))
                    sources = local_for_ctx + web_for_ctx
                    try:
                        self.app.store.save_question(
                            question, answer, [r['id'] for r in local_for_ctx])
                    except Exception:
                        pass
                    try:
                        if results and answer and any(k in answer for k in (
                                '没有覆盖', '没找到', '没有找到', '资料里没有')):
                            record_knowledge_gap(question)
                    except Exception:
                        pass
                    reminders = []
                    try:
                        seen = {r['id'] for r in results}
                        for hit in self.app.index.search(retrieve_query, top_k=5, tag=DIARY_TAG):
                            if hit['id'] in seen:
                                continue
                            reminders.append(hit)
                            if len(reminders) >= 3:
                                break
                    except Exception:
                        pass
                    elapsed = time.time() - started
                    self.app.root.after(0, lambda: self._done(
                        answer, sources, meta, elapsed, online, reminders))
                except Exception as exc:
                    message = str(exc)
                    self.app.root.after(0, lambda: self._failed(message))
            threading.Thread(target=work, daemon=True).start()

        def _done(self, answer, sources, meta, elapsed, online, reminders=None):
            self._busy = False
            meta = meta or {}
            self._show_answer(answer, sources=sources, reminders=reminders,
                              understanding=meta.get('understanding'))
            extra = ''
            if meta.get('dropped'):
                extra += ' · 筛掉 %d 条不相关' % meta['dropped']
            if meta.get('web'):
                extra += ' · 联网 %d 条' % meta['web']
            self.status_var.set('%s回答 · 命中 %d 条%s · 用时 %.1f 秒' % (
                '云端' if online else '本地', len(sources), extra, elapsed))

        def _direct_reply(self, reply, elapsed):
            self._busy = False
            self._show_answer(reply)
            self.status_var.set('直接回复（寒暄，不检索资料）· 用时 %.1f 秒' % elapsed)

        def _reminder_reply(self, req, created, elapsed):
            self._busy = False
            when = req.get('time') or ''
            title = req.get('title') or '待办'
            if created:
                text = ('已为你创建提醒，存进仓库的待办了：\n\n'
                        '- **%s**\n- 提醒时间：**%s**\n\n'
                        '到时间会通过托盘通知提醒你；可在仓库顶部的「提醒」里查看、改时间或删除。'
                        % (title, when))
                self.status_var.set('已创建提醒 · %s · 用时 %.1f 秒' % (when, elapsed))
            else:
                text = ('这条提醒已经存在：\n\n- **%s**\n- 提醒时间：**%s**\n\n'
                        '可以在仓库顶部的「提醒」里查看。' % (title, when))
                self.status_var.set('该提醒已存在 · %s' % when)
            self._show_answer(text)
            try:
                if when and when <= now_text()[:16]:
                    self.app.root.after(600, self.app.check_reminders)
            except Exception:
                pass

        def _failed(self, message):
            self._busy = False
            self._show_answer('出错了：\n' + message)
            self.status_var.set('失败')
    class KnowledgeGapDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.rows = []
            self.title('知识缺口（没答案的问题）')
            self.geometry('760x480')
            self.transient(app.root)
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(1, weight=1)
            tk.Label(self, text='问答时仓库里没覆盖到的问题（按次数排序）；可「再次提问」或去补资料。',
                     bg=BG, fg=MUTED, font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=16, pady=(12, 6))
            wrap = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            wrap.grid(row=1, column=0, sticky='nsew', padx=16)
            wrap.rowconfigure(0, weight=1)
            wrap.columnconfigure(0, weight=1)
            self.tree = ttk.Treeview(wrap, columns=('count', 'question', 'last'),
                                     show='headings', selectmode='browse')
            self.tree.heading('count', text='次数', anchor='w')
            self.tree.heading('question', text='没覆盖到的问题', anchor='w')
            self.tree.heading('last', text='最近一次', anchor='w')
            self.tree.column('count', width=50, anchor='w')
            self.tree.column('question', width=470, anchor='w')
            self.tree.column('last', width=140, anchor='w')
            self.tree.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(wrap, orient='vertical', command=self.tree.yview)
            scroll.grid(row=0, column=1, sticky='ns')
            self.tree.configure(yscrollcommand=scroll.set)
            self.tree.bind('<Double-1>', lambda _e: self.ask_again())
            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=2, column=0, sticky='ew', padx=16, pady=10)
            ttk.Button(buttons, text='再次提问', command=self.ask_again).pack(side='left')
            ttk.Button(buttons, text='删除选中', command=self.delete_selected).pack(
                side='left', padx=(8, 0))
            ttk.Button(buttons, text='清空', command=self.clear_all).pack(
                side='left', padx=(8, 0))
            ttk.Button(buttons, text='关闭', command=self.destroy).pack(side='right')
            self.bind('<Escape>', lambda _e: self.destroy())
            self.reload()

        def reload(self):
            self.rows = list(load_gaps().values())
            self.rows.sort(key=lambda x: x.get('last') or '', reverse=True)
            self.rows.sort(key=lambda x: -(int(x.get('count') or 0)))
            self.tree.delete(*self.tree.get_children())
            for idx, item in enumerate(self.rows):
                self.tree.insert('', 'end', iid=str(idx), values=(
                    item.get('count') or 0,
                    (item.get('question') or '')[:80],
                    (item.get('last') or '')[:16]))

        def ask_again(self):
            sel = self.tree.selection()
            if not sel:
                return
            idx = int(sel[0])
            if idx < 0 or idx >= len(self.rows):
                return
            q = self.rows[idx].get('question') or ''
            self.destroy()
            ask = self.app.ask
            ask.input_text.delete('1.0', 'end')
            ask.input_text.insert('1.0', q)
            ask.submit()

        def delete_selected(self):
            sel = self.tree.selection()
            if not sel:
                return
            idx = int(sel[0])
            if idx < 0 or idx >= len(self.rows):
                return
            gaps = load_gaps()
            gaps.pop(self.rows[idx].get('question'), None)
            save_gaps(gaps)
            self.reload()

        def clear_all(self):
            if not messagebox.askyesno(APP_TITLE, '清空所有知识缺口记录？', parent=self):
                return
            save_gaps({})
            self.reload()

    class ReminderDialog(tk.Toplevel):
        def __init__(self, app, due=None, show_all=False):
            super().__init__(app.root)
            self.app = app
            self.show_all = show_all
            self.due = due if due is not None else (
                all_reminders(app.store) if show_all
                else due_reminders(app.store))
            self.title('提醒列表' if show_all else '提醒')
            self.geometry('680x460')
            self.transient(app.root)
            self.grab_set()
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(1, weight=1)

            if not self.due:
                ttk.Label(self, text='还没有设置提醒。' if self.show_all
                          else '没有到期的提醒。', foreground=MUTED).grid(
                    row=0, column=0, sticky='w', padx=18, pady=(18, 0))
                buttons = tk.Frame(self, bg=BG)
                buttons.grid(row=2, column=0, sticky='ew', padx=18, pady=14)
                ttk.Button(buttons, text='关闭', command=self.destroy).pack(side='right')
                return

            tk.Label(self, text=('全部提醒（%d 条）' if self.show_all
                                 else '到期的提醒（%d 条）') % len(self.due), bg=BG,
                     fg='#333333', font=('Microsoft YaHei UI', 10)).grid(
                row=0, column=0, sticky='w', padx=18, pady=(16, 6))
            box = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            box.grid(row=1, column=0, sticky='nsew', padx=18)
            box.rowconfigure(0, weight=1)
            box.columnconfigure(0, weight=1)
            self.listbox = tk.Listbox(box, exportselection=False, bd=0,
                                      highlightthickness=0,
                                      font=('Microsoft YaHei UI', 10))
            self.listbox.grid(row=0, column=0, sticky='nsew')
            today = local_today()
            tomorrow = (datetime.date.today()
                        + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
            for entry in self.due:
                mark = ''
                day = entry['date'][:10]
                if self.show_all:
                    if day < today:
                        mark = '（已过）'
                    elif day == today:
                        mark = '（今天）'
                    elif day == tomorrow:
                        mark = '（明天）'
                self.listbox.insert('end', '%s%s  %s' % (
                    entry['date'], mark, entry['item']['title']))
            self.listbox.bind('<Double-Button-1>', self._open_item)
            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=2, column=0, sticky='ew', padx=18, pady=14)
            if self.show_all:
                ttk.Button(buttons, text='打开选中',
                           command=self._open_item).pack(side='left')
                ttk.Button(buttons, text='清除选中提醒',
                           command=self.clear_selected).pack(
                    side='left', padx=(8, 0))
            else:
                ttk.Button(buttons, text='知道了（清除提醒）',
                           command=self.clear).pack(side='left')
                ttk.Button(buttons, text='明天再提醒',
                           command=self.snooze).pack(side='left', padx=(8, 0))
            ttk.Button(buttons, text='关闭', command=self.destroy).pack(side='right')

        def _open_item(self, _event=None):
            selection = self.listbox.curselection()
            if not selection:
                return
            item_id = self.due[selection[0]]['item']['id']
            self.destroy()
            self.app.open_editor(item_id)

        def clear(self):
            for entry in self.due:
                set_item_reminder(self.app.store, entry['item']['id'], '')
            self.app.after_change('提醒已清除。')
            self.destroy()

        def snooze(self):
            for entry in self.due:
                raw = entry['date']
                try:
                    if len(raw) > 10:
                        target = (datetime.datetime.strptime(raw, '%Y-%m-%d %H:%M')
                                  + datetime.timedelta(days=1)).strftime(
                                      '%Y-%m-%d %H:%M')
                    else:
                        target = (datetime.date.today()
                                  + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
                except ValueError:
                    target = (datetime.date.today()
                              + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
                set_item_reminder(self.app.store, entry['item']['id'], target)
            self.app.after_change('已改为明天提醒。')
            self.destroy()

        def clear_selected(self):
            selection = self.listbox.curselection()
            if not selection:
                messagebox.showinfo(APP_TITLE, '先选中一条提醒。', parent=self)
                return
            entry = self.due[selection[0]]
            set_item_reminder(self.app.store, entry['item']['id'], '')
            self.app.after_change('提醒已清除。')
            self.destroy()

    class AskHistoryDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.rows = []
            self.title('问答历史')
            self.geometry('860x620')
            self.transient(app.root)
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(2, weight=1)
            self.rowconfigure(3, weight=1)

            top = tk.Frame(self, bg=BG)
            top.grid(row=0, column=0, sticky='ew', padx=16, pady=(12, 4))
            top.columnconfigure(0, weight=1)
            self.search_var = tk.StringVar()
            ent = tk.Entry(top, textvariable=self.search_var, bd=0,
                           highlightbackground=LINE, highlightthickness=1,
                           font=('Microsoft YaHei UI', 10))
            ent.grid(row=0, column=0, sticky='ew', ipady=5)
            ent.bind('<Return>', lambda _e: self.reload())
            ttk.Button(top, text='搜索', command=self.reload).grid(
                row=0, column=1, padx=(6, 0))
            ttk.Button(top, text='显示全部', command=self.show_all).grid(
                row=0, column=2, padx=(6, 0))
            self.count_var = tk.StringVar(value='')
            tk.Label(self, textvariable=self.count_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=0, sticky='w', padx=16, pady=(2, 4))

            wrap = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            wrap.grid(row=2, column=0, sticky='nsew', padx=16, pady=(0, 8))
            wrap.rowconfigure(0, weight=1)
            wrap.columnconfigure(0, weight=1)
            self.tree = ttk.Treeview(wrap, columns=('time', 'question'),
                                     show='headings', selectmode='browse')
            self.tree.heading('time', text='时间', anchor='w')
            self.tree.heading('question', text='问题', anchor='w')
            self.tree.column('time', width=130, anchor='w')
            self.tree.column('question', width=640, anchor='w')
            self.tree.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(wrap, orient='vertical', command=self.tree.yview)
            scroll.grid(row=0, column=1, sticky='ns')
            self.tree.configure(yscrollcommand=scroll.set)
            self.tree.bind('<<TreeviewSelect>>', self._on_select)
            self.tree.bind('<Double-1>', lambda _e: self.ask_again())

            ans_wrap = tk.Frame(self, bg=CARD, highlightbackground=LINE,
                                highlightthickness=1)
            ans_wrap.grid(row=3, column=0, sticky='nsew', padx=16)
            ans_wrap.rowconfigure(0, weight=1)
            ans_wrap.columnconfigure(0, weight=1)
            self.answer = tk.Text(ans_wrap, wrap='word', bd=0, highlightthickness=0,
                                  bg=CARD, fg='#222222', state='disabled',
                                  font=('Microsoft YaHei UI', 10), padx=12, pady=10)
            self.answer.grid(row=0, column=0, sticky='nsew')
            scroll2 = ttk.Scrollbar(ans_wrap, orient='vertical',
                                    command=self.answer.yview)
            scroll2.grid(row=0, column=1, sticky='ns')
            self.answer.configure(yscrollcommand=scroll2.set)

            btns = tk.Frame(self, bg=BG)
            btns.grid(row=4, column=0, sticky='ew', padx=16, pady=10)
            ttk.Button(btns, text='再次提问', command=self.ask_again).pack(side='left')
            tk.Label(btns, text='选中一条看答案；双击或点「再次提问」重新问一遍',
                     bg=BG, fg='#999999', font=('Microsoft YaHei UI', 9)).pack(
                side='left', padx=(10, 0))
            ttk.Button(btns, text='关闭', command=self.destroy).pack(side='right')

            self.bind('<Escape>', lambda _e: self.destroy())
            self.reload()

        def show_all(self):
            self.search_var.set('')
            self.reload()

        def reload(self):
            q = self.search_var.get().strip()
            try:
                rows = self.app.store.search_questions(q, limit=300)
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '读取问答历史失败：%s' % exc, parent=self)
                return
            self.rows = list(rows)
            self.tree.delete(*self.tree.get_children())
            for row in self.rows:
                self.tree.insert('', 'end', iid=str(row['id']), values=(
                    (row['created_at'] or '')[:16],
                    (row['question'] or '').replace('\n', ' ')[:90]))
            self.count_var.set('共 %d 条问答记录%s' % (
                len(self.rows), ('（包含「%s」）' % q) if q else ''))
            try:
                self.answer.configure(state='normal')
                self.answer.delete('1.0', 'end')
                self.answer.configure(state='disabled')
            except Exception:
                pass

        def _on_select(self, _event=None):
            selection = self.tree.selection()
            if not selection:
                return
            index = self.tree.index(selection[0])
            if index < 0 or index >= len(self.rows):
                return
            row = self.rows[index]
            text = '【问】%s\n\n%s\n\n—— %s' % (
                row['question'] or '', row['answer'] or '（没有保存到回答）',
                row['created_at'] or '')
            self.answer.configure(state='normal')
            self.answer.delete('1.0', 'end')
            self.answer.insert('1.0', text)
            self.answer.configure(state='disabled')

        def ask_again(self):
            selection = self.tree.selection()
            if not selection:
                return
            index = self.tree.index(selection[0])
            if index < 0 or index >= len(self.rows):
                return
            question = self.rows[index]['question'] or ''
            self.destroy()
            ask = self.app.ask
            ask.input_text.delete('1.0', 'end')
            ask.input_text.insert('1.0', question)
            ask.submit()

    class ConflictDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.findings = {}
            self._scanning = False
            self.title('检查矛盾与过时')
            self.geometry('900x560')
            self.transient(app.root)
            self.grab_set()
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(2, weight=1)

            tk.Label(self, text='找出内容相似、可能互相矛盾的条目，由模型判断哪条已过时。',
                     bg=BG, fg=MUTED, font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=18, pady=(14, 2))
            self.status_var = tk.StringVar(value='准备检查…')
            tk.Label(self, textvariable=self.status_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=0, sticky='w', padx=18)

            wrap = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            wrap.grid(row=2, column=0, sticky='nsew', padx=18, pady=(8, 0))
            wrap.rowconfigure(0, weight=1)
            wrap.columnconfigure(0, weight=1)
            self.tree = ttk.Treeview(wrap, columns=('old', 'new', 'reason'),
                                     show='headings', selectmode='browse')
            for column, text, width in (('old', '过时条目', 250),
                                        ('new', '较新/替代条目', 250),
                                        ('reason', '模型依据', 350)):
                self.tree.heading(column, text=text)
                self.tree.column(column, width=width, anchor='w')
            self.tree.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(wrap, orient='vertical', command=self.tree.yview)
            self.tree.configure(yscrollcommand=scroll.set)
            scroll.grid(row=0, column=1, sticky='ns')
            self.tree.bind('<Double-1>', lambda _e: self.open_selected())

            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=3, column=0, sticky='ew', padx=18, pady=12)
            ttk.Button(buttons, text='把选中的旧条标记为过时',
                       command=self.apply_selected).pack(side='left')
            ttk.Button(buttons, text='全部标记',
                       command=self.apply_all).pack(side='left', padx=(8, 0))
            ttk.Button(buttons, text='打开选中条目',
                       command=self.open_selected).pack(side='left', padx=(8, 0))
            ttk.Button(buttons, text='重新检查',
                       command=self.start_scan).pack(side='left', padx=(8, 0))
            ttk.Button(buttons, text='关闭', command=self.destroy).pack(side='right')

            self.app.root.after(300, self.start_scan)

        def start_scan(self):
            if self._scanning:
                return
            try:
                if not self.winfo_exists():
                    return
            except Exception:
                return
            self._scanning = True
            for row in self.tree.get_children():
                self.tree.delete(row)
            self.findings.clear()
            self.status_var.set('正在比对相似条目…')
            ollama = self.app.ollama
            s = self.app.settings
            c_kind, c_model = task_model(s, 'conflict')
            cfg = None
            judge_model = None
            if c_kind == 'local' and c_model:
                judge_model = c_model
                judge_name = c_model + '（本地）'
            elif c_kind == 'api' and c_model:
                cfg = api_config_with_model(ai_config(s), c_model)
                if cfg:
                    judge_name = c_model + '（云端 API）'
                else:
                    judge_name = ollama.chat_model
            else:
                cfg = ai_config(s)
                try:
                    judge_name = (('云端 API · ' + cfg['model']) if cfg
                                  else ollama.resolve_chat_model())
                except Exception:
                    judge_name = '本地模型'

            def work():
                try:
                    pairs = find_conflict_candidates(self.app.store)
                except Exception as exc:
                    message = str(exc)[:80]
                    self.app.root.after(0, lambda: self._done_scan(
                        [], '检查失败：%s' % message))
                    return
                findings = []
                total = len(pairs)
                for index, (row_a, row_b, _sim) in enumerate(pairs, 1):
                    self.app.root.after(
                        0, lambda i=index, n=total: self._progress(
                            '正在判断 %d/%d（%s）…' % (i, n, judge_name)))
                    try:
                        verdict = judge_conflict_pair(ollama, cfg, row_a, row_b,
                                                      model=judge_model)
                    except Exception:
                        continue
                    if verdict.get('conflict'):
                        findings.append((row_a, row_b, verdict))
                self.app.root.after(0, lambda: self._done_scan(
                    findings, '检查完成：比对 %d 组相似条目，发现 %d 组矛盾。'
                    % (total, len(findings))))

            threading.Thread(target=work, daemon=True).start()

        def _progress(self, text):
            try:
                if self.winfo_exists():
                    self.status_var.set(text)
            except Exception:
                pass

        def _done_scan(self, findings, message):
            try:
                if not self.winfo_exists():
                    return
            except Exception:
                return
            self._scanning = False
            self.status_var.set(message)
            for row_a, row_b, verdict in findings:
                if verdict.get('stale') == 'A':
                    old, new = row_a, row_b
                else:
                    old, new = row_b, row_a
                iid = '%s_%s' % (old['id'], new['id'])
                self.findings[iid] = (old, new, verdict)
                self.tree.insert('', 'end', iid=iid, values=(
                    '%s  %s' % (old['id'], (old['title'] or '')[:30]),
                    '%s  %s' % (new['id'], (new['title'] or '')[:30]),
                    verdict.get('reason') or verdict.get('stale_points') or ''))

        def apply_selected(self):
            selection = self.tree.selection()
            if not selection:
                messagebox.showinfo(APP_TITLE, '先在列表里选一组。', parent=self)
                return
            self._apply(list(selection))

        def apply_all(self):
            ids = list(self.tree.get_children())
            if not ids:
                return
            self._apply(ids)

        def _apply(self, ids):
            count = 0
            for iid in ids:
                entry = self.findings.get(iid)
                if not entry:
                    continue
                old, new, _verdict = entry
                try:
                    mark_item_stale(self.app.store, old['id'], new['id'])
                except Exception as exc:
                    messagebox.showerror(APP_TITLE, '标记失败：%s' % exc, parent=self)
                    return
                count += 1
                if self.tree.exists(iid):
                    self.tree.delete(iid)
                self.findings.pop(iid, None)
            if count:
                self.app.after_change('已把 %d 条旧记录标记为过时。' % count)
                self.status_var.set(
                    '已标记 %d 条过时；它们仍可检索，但回答会提示不要采用旧信息。' % count)

        def open_selected(self):
            selection = self.tree.selection()
            if not selection:
                return
            entry = self.findings.get(selection[0])
            if not entry:
                return
            old, _new, _verdict = entry
            self.destroy()
            self.app.open_editor(old['id'])

    class DatePickerPopup(tk.Toplevel):
        WEEK = ('一', '二', '三', '四', '五', '六', '日')

        def __init__(self, parent, var):
            super().__init__(parent)
            self.var = var
            self.title('选择日期')
            self.transient(parent)
            self.attributes('-topmost', True)
            self.grab_set()
            self.configure(bg=BG)
            self.resizable(False, False)

            self.date = datetime.date.today()
            self.time_text = ''
            raw = (var.get() or '').strip().replace('T', ' ')
            parts = raw.split()
            if parts:
                try:
                    self.date = datetime.datetime.strptime(
                        parts[0], '%Y-%m-%d').date()
                except ValueError:
                    pass
            if len(parts) > 1:
                self.time_text = parts[1][:5]

            self.month_var = tk.StringVar()
            self.hour_var = tk.StringVar(value='09')
            self.minute_var = tk.StringVar(value='00')
            self.no_time_var = tk.BooleanVar(value=not bool(self.time_text))
            if self.time_text:
                try:
                    parsed = datetime.datetime.strptime(self.time_text, '%H:%M')
                    self.hour_var.set('%02d' % parsed.hour)
                    self.minute_var.set('%02d' % parsed.minute)
                except ValueError:
                    self.no_time_var.set(True)
            self.day_btns = []
            self._build()
            self._render()
            self.update_idletasks()
            px = parent.winfo_rootx() + max(
                0, (parent.winfo_width() - self.winfo_width()) // 2)
            py = parent.winfo_rooty() + 40
            self.geometry('+%d+%d' % (max(0, px), max(0, py)))
            self.bind('<Escape>', lambda _e: self.destroy())

        def _build(self):
            head = tk.Frame(self, bg=BG)
            head.grid(row=0, column=0, sticky='ew', padx=10, pady=(10, 4))
            tk.Button(head, text='‹', relief='flat', bd=0, bg=BG, fg='#333333',
                      font=('Microsoft YaHei UI', 12), width=2, cursor='hand2',
                      command=lambda: self._shift(-1)).pack(side='left')
            tk.Label(head, textvariable=self.month_var, bg=BG, fg='#222222',
                     font=('Microsoft YaHei UI', 11, 'bold')).pack(
                side='left', expand=True)
            tk.Button(head, text='›', relief='flat', bd=0, bg=BG, fg='#333333',
                      font=('Microsoft YaHei UI', 12), width=2, cursor='hand2',
                      command=lambda: self._shift(1)).pack(side='left')
            tk.Button(head, text='今天', relief='flat', bd=0, bg='#eef4ff',
                      fg=ACCENT, font=('Microsoft YaHei UI', 9), cursor='hand2',
                      command=self._today).pack(side='left', padx=(8, 0))
            tk.Button(head, text='现在', relief='flat', bd=0, bg='#eef4ff',
                      fg=ACCENT, font=('Microsoft YaHei UI', 9), cursor='hand2',
                      command=self._now).pack(side='left', padx=(4, 0))

            grid = tk.Frame(self, bg=BG)
            grid.grid(row=1, column=0, padx=10)
            for index, name in enumerate(self.WEEK):
                tk.Label(grid, text=name, bg=BG, fg=MUTED,
                         font=('Microsoft YaHei UI', 9), width=3).grid(
                    row=0, column=index)
            for row in range(6):
                for column in range(7):
                    btn = tk.Button(grid, text='', width=3, relief='flat', bd=0,
                                    bg=BG, fg='#333333',
                                    font=('Microsoft YaHei UI', 10),
                                    cursor='hand2', state='disabled')
                    btn.grid(row=row + 1, column=column, padx=1, pady=1)
                    self.day_btns.append(btn)

            time_row = tk.Frame(self, bg=BG)
            time_row.grid(row=2, column=0, sticky='ew', padx=10, pady=(8, 0))
            tk.Label(time_row, text='时间', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.hour_spin = ttk.Spinbox(
                time_row, textvariable=self.hour_var, from_=0, to=23,
                wrap=True, width=3, justify='center', format='%02.0f')
            self.hour_spin.pack(side='left', padx=(6, 2))
            tk.Label(time_row, text='时', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.minute_spin = ttk.Spinbox(
                time_row, textvariable=self.minute_var, from_=0, to=59,
                wrap=True, width=3, justify='center', format='%02.0f')
            self.minute_spin.pack(side='left', padx=(6, 2))
            tk.Label(time_row, text='分', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            ttk.Checkbutton(time_row, text='不设时间',
                            variable=self.no_time_var,
                            command=self._toggle_time).pack(
                side='left', padx=(12, 0))
            tk.Label(time_row, text='滚轮可调', bg=BG, fg='#999999',
                     font=('Microsoft YaHei UI', 8)).pack(side='left', padx=(8, 0))
            self.hour_spin.bind('<MouseWheel>', lambda e: self._bump(
                self.hour_var, 0, 23, 1, e.delta))
            self.minute_spin.bind('<MouseWheel>', lambda e: self._bump(
                self.minute_var, 0, 59, 5, e.delta))
            self._toggle_time()

            foot = tk.Frame(self, bg=BG)
            foot.grid(row=3, column=0, sticky='ew', padx=10, pady=(10, 12))
            ttk.Button(foot, text='清除', command=self._clear).pack(side='left')
            ttk.Button(foot, text='确定', command=self._confirm).pack(side='right')
            ttk.Button(foot, text='取消', command=self.destroy).pack(
                side='right', padx=(0, 8))

        def _render(self):
            self.month_var.set('%d 年 %d 月' % (self.date.year, self.date.month))
            weeks = calendar.Calendar(0).monthdayscalendar(
                self.date.year, self.date.month)
            days = [day for week in weeks for day in week]
            while len(days) < 42:
                days.append(0)
            for index, day in enumerate(days[:42]):
                btn = self.day_btns[index]
                if not day:
                    btn.configure(text='', state='disabled', bg=BG)
                    continue
                selected = (day == self.date.day)
                btn.configure(
                    text=str(day), state='normal',
                    bg=ACCENT if selected else BG,
                    fg='white' if selected else '#333333',
                    activebackground=ACCENT if selected else '#eef4ff',
                    activeforeground='white' if selected else '#333333',
                    command=lambda d=day: self._pick(d))

        def _bump(self, var, low, high, step, delta):
            try:
                value = int(var.get())
            except ValueError:
                value = low
            value += step if delta > 0 else -step
            value = low + (value - low) % (high - low + 1)
            var.set('%02d' % value)
            return 'break'

        def _toggle_time(self):
            state = 'disabled' if self.no_time_var.get() else 'normal'
            try:
                self.hour_spin.configure(state=state)
                self.minute_spin.configure(state=state)
            except Exception:
                pass

        def _pick(self, day):
            self.date = datetime.date(self.date.year, self.date.month, day)
            self._render()

        def _shift(self, delta):
            year, month = self.date.year, self.date.month + delta
            if month < 1:
                year, month = year - 1, 12
            elif month > 12:
                year, month = year + 1, 1
            last = calendar.monthrange(year, month)[1]
            self.date = datetime.date(year, month, min(self.date.day, last))
            self._render()

        def _today(self):
            self.date = datetime.date.today()
            self._render()

        def _now(self):
            now = datetime.datetime.now()
            self.date = now.date()
            self.hour_var.set('%02d' % now.hour)
            self.minute_var.set('%02d' % now.minute)
            self.no_time_var.set(False)
            self._toggle_time()
            self._render()

        def _confirm(self):
            value = self.date.strftime('%Y-%m-%d')
            if not self.no_time_var.get():
                try:
                    hour = int(self.hour_var.get())
                    minute = int(self.minute_var.get())
                    if not (0 <= hour <= 23 and 0 <= minute <= 59):
                        raise ValueError
                except ValueError:
                    messagebox.showinfo(APP_TITLE, '小时应为 0-23，分钟应为 0-59。',
                                        parent=self)
                    return
                value += ' %02d:%02d' % (hour, minute)
            self.var.set(value)
            self.destroy()

        def _clear(self):
            self.var.set('')
            self.destroy()

    class QuickNoteDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.title('随手记')
            self.geometry('520x540')
            self._image_path = ''
            self._image_paths = []
            self._recognizing = False
            self.attributes('-topmost', True)
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(1, weight=1)

            tk.Label(self, text='记点什么：私事、琐事、想法都行。', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=18, pady=(14, 6))
            box = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            box.grid(row=1, column=0, sticky='nsew', padx=18)
            box.rowconfigure(0, weight=1)
            box.columnconfigure(0, weight=1)
            self.text = tk.Text(box, wrap='word', bd=0, highlightthickness=0, bg=CARD,
                                fg='#222222', font=('Microsoft YaHei UI', 11),
                                padx=10, pady=8)
            self.text.grid(row=0, column=0, sticky='nsew')
            self.text.focus_set()

            meta = tk.Frame(self, bg=BG)
            meta.grid(row=2, column=0, sticky='ew', padx=18, pady=(10, 0))
            meta.columnconfigure(1, weight=1)
            tk.Label(meta, text='标题', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=0, sticky='w')
            self.title_var = tk.StringVar()
            tk.Entry(meta, textvariable=self.title_var, bd=0, highlightbackground=LINE,
                     highlightthickness=1).grid(row=0, column=1, sticky='ew',
                                                padx=(6, 12), ipady=4)
            tk.Label(meta, text='分类', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=2, sticky='w')
            self.cat_var = tk.StringVar()
            self.cat_box = ttk.Combobox(
                meta, textvariable=self.cat_var, width=12,
                values=[row['name'] for row in app.store.categories()])
            self.cat_box.grid(row=0, column=3, sticky='w', padx=(6, 0))

            self.todo_var = tk.BooleanVar(value=False)
            mode_row = tk.Frame(self, bg=BG)
            mode_row.grid(row=3, column=0, sticky='w', padx=18, pady=(8, 0))
            tk.Label(mode_row, text='类型', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            tk.Radiobutton(mode_row, text='日记', variable=self.todo_var,
                           value=False, bg=BG, fg='#333333',
                           activebackground=BG, selectcolor=BG,
                           font=('Microsoft YaHei UI', 9),
                           command=self._toggle_mode).pack(side='left', padx=(8, 0))
            tk.Radiobutton(mode_row, text='待办（设置提醒）', variable=self.todo_var,
                           value=True, bg=BG, fg='#333333',
                           activebackground=BG, selectcolor=BG,
                           font=('Microsoft YaHei UI', 9),
                           command=self._toggle_mode).pack(side='left', padx=(8, 0))
            imgrow = tk.Frame(self, bg=BG)
            imgrow.grid(row=4, column=0, sticky='ew', padx=18, pady=(6, 0))
            ttk.Button(imgrow, text='添加图片…',
                       command=self.import_image).pack(side='left')
            ttk.Button(imgrow, text='添加文件夹…',
                       command=self.import_folder).pack(side='left', padx=(6, 0))
            ttk.Button(imgrow, text='一键截图',
                       command=self.screenshot).pack(side='left', padx=(6, 0))
            self.img_label = tk.StringVar(value='识别图片里的文字和日期，自动设置提醒')
            tk.Label(imgrow, textvariable=self.img_label, bg=BG, fg='#999999',
                     font=('Microsoft YaHei UI', 9)).pack(side='left', padx=(8, 0))
            self.rem_frame = tk.Frame(self, bg=BG)
            self.rem_frame.grid(row=5, column=0, sticky='ew', padx=18, pady=(6, 0))
            rem = self.rem_frame
            tk.Label(rem, text='提醒时间', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.reminder_var = tk.StringVar()
            tk.Entry(rem, textvariable=self.reminder_var, width=18, bd=0,
                     highlightbackground=LINE, highlightthickness=1).pack(
                side='left', padx=(6, 6), ipady=3)
            ttk.Button(rem, text='选择…', width=6,
                       command=lambda: DatePickerPopup(self, self.reminder_var)).pack(
                side='left', padx=(0, 8))
            tk.Label(rem, text='留空不提醒', bg=BG, fg='#999999',
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.status_var = tk.StringVar(value='')
            tk.Label(self, textvariable=self.status_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=6, column=0, sticky='w', padx=18)
            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=7, column=0, sticky='ew', padx=18, pady=(8, 14))
            ttk.Button(buttons, text='保存（Ctrl+S）', command=self.save).pack(side='right')
            ttk.Button(buttons, text='取消', command=self.destroy).pack(
                side='right', padx=(0, 8))
            self.bind('<Control-s>', lambda _e: self.save())
            self.bind('<Escape>', lambda _e: self.destroy())
            self._toggle_mode()

        def _toggle_mode(self):
            if self.todo_var.get():
                self.rem_frame.grid()
            else:
                self.reminder_var.set('')
                self.rem_frame.grid_remove()

        def import_image(self):
            path = filedialog.askopenfilename(
                parent=self, title='选择图片',
                filetypes=[('图片', '*.png *.jpg *.jpeg *.webp *.bmp'),
                           ('所有文件', '*.*')])
            if not path:
                return
            if self._recognizing:
                return
            self._recognizing = True
            self.img_label.set('识别中…')
            self.status_var.set('识别图片中…')

            def work():
                try:
                    data = image_note_data(
                        self.app.ollama, path,
                        progress=lambda t: self.app.root.after(
                            0, lambda: self.img_label.set(t)))
                    self.app.root.after(0, lambda: self._apply_image(path, data))
                except Exception as exc:
                    def fail(msg=str(exc)[:60]):
                        self._recognizing = False
                        self.status_var.set('')
                        self.img_label.set('识别失败：%s' % msg)
                    self.app.root.after(0, fail)
            threading.Thread(target=work, daemon=True).start()

        def _progress(self, text):
            try:
                if self.winfo_exists():
                    self.img_label.set(text)
            except Exception:
                pass

        def import_folder(self):
            folder = filedialog.askdirectory(parent=self, title='选择图片文件夹')
            if not folder:
                return
            exts = ('.png', '.jpg', '.jpeg', '.webp', '.bmp')
            paths = []
            try:
                for root_dir, _dirs, files in os.walk(folder):
                    for name in files:
                        if os.path.splitext(name)[1].lower() in exts:
                            paths.append(os.path.join(root_dir, name))
            except OSError as exc:
                self.img_label.set('打不开文件夹：%s' % str(exc)[:40])
                return
            paths.sort()
            if not paths:
                self.img_label.set('这个文件夹里没有图片')
                return
            if self._recognizing:
                return
            total = len(paths)
            if total > 30:
                minutes = max(1, int(total * 50 / 60))
                if not messagebox.askyesno(
                        APP_TITLE,
                        '共 %d 张图片，本地识别大约需要 %d 分钟，'
                        '识别期间这个窗口不能关闭。继续吗？' % (total, minutes),
                        parent=self):
                    return
            self._recognizing = True
            self.status_var.set('识别图片中…')
            self.img_label.set('准备识别 %d 张图片…' % total)

            def work():
                results = []
                for idx, path in enumerate(paths, 1):
                    name = os.path.basename(path)
                    self.app.root.after(
                        0, lambda i=idx, n=name: self._progress(
                            '识别 %d/%d：%s' % (i, total, n[:20])))
                    try:
                        data = image_note_data(self.app.ollama, path)
                        results.append((path, data or {}, ''))
                    except Exception as exc:
                        results.append((path, {}, str(exc)[:60]))
                self.app.root.after(0, lambda: self._apply_batch(results))

            threading.Thread(target=work, daemon=True).start()

        def _apply_batch(self, items):
            try:
                if not self.winfo_exists():
                    return
            except Exception:
                return
            self._recognizing = False
            self.status_var.set('')
            blocks, dates, ok, failed = [], [], 0, 0
            for path, data, err in items:
                data = data or {}
                events = image_note_events(data)
                reminder = str(data.get('reminder') or '').strip()
                body = image_note_text(data)
                if err:
                    failed += 1
                    blocks.append('·［%s 识别失败］' % os.path.basename(path))
                elif not body:
                    failed += 1
                    blocks.append('·［%s 没识别出有效信息］' % os.path.basename(path))
                else:
                    ok += 1
                    if body not in blocks:
                        blocks.append(body)
                for ev in events:
                    if ev['deadline']:
                        dates.append(ev['deadline'])
                if reminder:
                    try:
                        dates.append(validate_reminder(reminder))
                    except ValueError:
                        pass
                self._attach_image(path)
            if blocks:
                cur = self.text.get('1.0', 'end-1c').rstrip()
                self.text.insert('end', ('\n\n' if cur else '')
                                 + '\n\n'.join(blocks))
            note = '已提取 %d 张要点' % ok
            if failed:
                note += '，%d 张没成功' % failed
            if self.todo_var.get() and dates:
                early = min(dates)
                if not self.reminder_var.get().strip():
                    self.reminder_var.set(early)
                    note += '｜最早提醒 %s' % early
            self.img_label.set(note[:80])

        def _attach_image(self, path):
            try:
                img_dir = os.path.join(HERE, '图片')
                os.makedirs(img_dir, exist_ok=True)
                if (os.path.abspath(os.path.dirname(path))
                        == os.path.abspath(img_dir)):
                    dest = path
                else:
                    base = os.path.splitext(os.path.basename(path))[0][:40]
                    dest = os.path.join(
                        img_dir,
                        time.strftime('%Y%m%d-%H%M%S_')
                        + '%02d_' % len(self._image_paths)
                        + base + os.path.splitext(path)[1])
                    shutil.copy2(path, dest)
                self._image_paths.append(dest)
                if not self._image_path:
                    self._image_path = dest
            except Exception:
                pass

        def screenshot(self):
            if self._recognizing:
                return
            try:
                from PIL import ImageGrab
            except Exception:
                self.img_label.set('缺少 Pillow 组件，无法截图')
                return
            self.img_label.set('准备截图…')
            try:
                self.attributes('-alpha', 0.0)
                self.update_idletasks()
            except Exception:
                pass

            def grab():
                shot, err = '', ''
                try:
                    img = ImageGrab.grab(all_screens=True)
                    img_dir = os.path.join(HERE, '图片')
                    os.makedirs(img_dir, exist_ok=True)
                    shot = os.path.join(
                        img_dir, time.strftime('截图-%Y%m%d-%H%M%S.png'))
                    img.save(shot)
                except Exception as exc:
                    err = str(exc)[:60]
                self.app.root.after(0, lambda: self._after_shot(shot, err))

            self.app.root.after(450, grab)

        def _after_shot(self, shot, err):
            try:
                self.attributes('-alpha', 1.0)
            except Exception:
                pass
            try:
                if not self.winfo_exists():
                    return
            except Exception:
                return
            try:
                self.deiconify()
                self.attributes('-topmost', True)
                self.lift()
                self.focus_force()
                if self.state() != 'normal':
                    self.deiconify()
                    self.lift()
            except Exception:
                pass
            if err or not shot:
                self.img_label.set('截图失败：%s' % (err or '未知错误'))
                return
            self._recognize_async(shot, '识别截图中…')

        def _recognize_async(self, path, status_text):
            if self._recognizing:
                return
            self._recognizing = True
            self.status_var.set(status_text)
            self.img_label.set('识别中…')

            def work():
                try:
                    data = image_note_data(self.app.ollama, path)
                    self.app.root.after(0, lambda: self._apply_image(path, data))
                except Exception as exc:
                    def fail(msg=str(exc)[:60]):
                        self._recognizing = False
                        self.status_var.set('')
                        self.img_label.set('识别失败：%s' % msg)
                    self.app.root.after(0, fail)

            threading.Thread(target=work, daemon=True).start()

        def _apply_image(self, path, data):
            try:
                if not self.winfo_exists():
                    return
            except Exception:
                return
            self._recognizing = False
            self.status_var.set('')
            data = data or {}
            events = image_note_events(data)
            reminder = str(data.get('reminder') or '').strip()
            if len(events) >= 2 and self.todo_var.get():
                self._ask_split(events, reminder, path)
                return
            body = image_note_text(data)
            if body and body not in self.text.get('1.0', 'end-1c'):
                cur = self.text.get('1.0', 'end-1c').rstrip()
                self.text.insert('end', ('\n' if cur else '') + body)
            note = '已提取要点' if body else '没识别出有效信息'
            valid = ''
            if reminder:
                try:
                    valid = validate_reminder(reminder)
                except ValueError:
                    valid = ''
            if not valid and events:
                valid = min((ev['deadline'] for ev in events if ev['deadline']),
                            default='')
            if (self.todo_var.get() and valid
                    and not self.reminder_var.get().strip()):
                self.reminder_var.set(valid)
                note += '｜已自动设置提醒 %s' % valid
            self.img_label.set(note[:80])
            self._attach_image(path)

        def _ask_split(self, events, reminder='', path=''):
            win = tk.Toplevel(self)
            win.title('这张图里有 %d 个事项' % len(events))
            win.geometry('660x430')
            win.transient(self)
            win.attributes('-topmost', True)
            win.grab_set()
            win.configure(bg=BG)
            win.columnconfigure(0, weight=1)
            win.rowconfigure(1, weight=1)

            tk.Label(win, text='可以拆成 %d 条独立笔记（每条带自己的提醒），也可以合并成一条。'
                     % len(events), bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=16, pady=(12, 4))
            box = tk.Frame(win, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            box.grid(row=1, column=0, sticky='nsew', padx=16)
            box.rowconfigure(0, weight=1)
            box.columnconfigure(0, weight=1)
            listing = tk.Text(box, wrap='word', bd=0, highlightthickness=0, bg=CARD,
                              fg='#222222', font=('Microsoft YaHei UI', 10),
                              padx=8, pady=6)
            listing.grid(row=0, column=0, sticky='nsew')
            lines = []
            for index, ev in enumerate(events, 1):
                head = '%d. %s' % (index, ev['title'])
                if ev['deadline']:
                    head += '（截止 %s）' % ev['deadline']
                detail = (ev['points'] or '').replace('\n', ' ')[:90]
                lines.append(head + ('\n   ' + detail if detail else ''))
            listing.insert('1.0', '\n'.join(lines))
            listing.configure(state='disabled')

            buttons = tk.Frame(win, bg=BG)
            buttons.grid(row=2, column=0, sticky='ew', padx=16, pady=10)

            def split():
                win.destroy()
                if path:
                    self._attach_image(path)
                self._save_split(events)

            def merge():
                win.destroy()
                if path:
                    self._attach_image(path)
                body = image_note_text({'events': events})
                if body and body not in self.text.get('1.0', 'end-1c'):
                    cur = self.text.get('1.0', 'end-1c').rstrip()
                    self.text.insert('end', ('\n' if cur else '') + body)
                valid = ''
                try:
                    if reminder:
                        valid = validate_reminder(reminder)
                except ValueError:
                    valid = ''
                if not valid:
                    valid = min((ev['deadline'] for ev in events if ev['deadline']),
                                default='')
                if (self.todo_var.get() and valid
                        and not self.reminder_var.get().strip()):
                    self.reminder_var.set(valid)
                self.img_label.set('已合并为一条（%d 个事项）%s' % (
                    len(events), '｜提醒 %s' % valid if valid else ''))

            ttk.Button(buttons, text='拆成 %d 条笔记' % len(events),
                       command=split).pack(side='left')
            ttk.Button(buttons, text='合并为一条',
                       command=merge).pack(side='left', padx=(8, 0))
            ttk.Button(buttons, text='取消', command=win.destroy).pack(side='right')

        def _save_split(self, events):
            category_name = self.cat_var.get().strip()
            category_id = (self.app.store.category_by_name(category_name)['id']
                           if category_name else None)
            paths = list(self._image_paths)
            if not paths and self._image_path:
                paths = [self._image_path]
            img_lines = ''
            for img_path in paths:
                img_lines += ('\n\n' if img_lines else '') + '[图片] ' + os.path.relpath(
                    img_path, HERE)
            added = skipped = 0
            for ev in events:
                content = (ev['points'] or ev['title']) + img_lines
                tags = [now_text()[:10]]
                if not self.todo_var.get():
                    tags.insert(0, DIARY_TAG)
                if paths:
                    tags.append('图片')
                if ev['deadline'] and self.todo_var.get():
                    tags.append(REMINDER_PREFIX + ev['deadline'])
                try:
                    _item_id, created = self.app.store.add_item(
                        ev['title'] or derive_title(content), content,
                        category_id, tags, source='随手记')
                except Exception as exc:
                    messagebox.showerror(APP_TITLE, '保存失败：%s' % exc, parent=self)
                    return
                if created:
                    added += 1
                else:
                    skipped += 1
            message = '已拆成 %d 条笔记' % added
            if skipped:
                message += '（%d 条内容重复已跳过）' % skipped
            self.app.after_change(message)
            self.destroy()

        def save(self):
            content = self.text.get('1.0', 'end-1c').strip()
            paths = list(self._image_paths)
            if not paths and self._image_path:
                paths = [self._image_path]
            if not content and not paths:
                messagebox.showinfo(APP_TITLE, '先写点内容。', parent=self)
                return
            for img_path in paths:
                rel = os.path.relpath(img_path, HERE)
                content = (content + '\n\n' if content else '') + '[图片] ' + rel
            title = self.title_var.get().strip() or derive_title(content)
            category_name = self.cat_var.get().strip()
            category_id = (self.app.store.category_by_name(category_name)['id']
                           if category_name else None)
            try:
                reminder = validate_reminder(self.reminder_var.get())
            except ValueError:
                messagebox.showinfo(
                    APP_TITLE, '提醒时间格式应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM。',
                    parent=self)
                return
            tags = [now_text()[:10]]
            if self.todo_var.get():
                pass
            else:
                tags.insert(0, DIARY_TAG)
                reminder = ''
                content = (content.rstrip()
                           + '\n\n[记录于 %s]'
                           % datetime.datetime.now().strftime('%Y-%m-%d %H:%M')).strip()
            if paths:
                tags.append('图片')
            if reminder:
                tags.append(REMINDER_PREFIX + reminder)
            try:
                _item_id, created = self.app.store.add_item(
                    title, content, category_id, tags, source='随手记')
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '保存失败：%s' % exc, parent=self)
                return
            if not created:
                messagebox.showinfo(APP_TITLE, '仓库里已有相同内容。', parent=self)
            self.app.after_change('已记下：%s' % title)
            if reminder and reminder[:10] <= local_today():
                self.app.root.after(400, self.app.check_reminders)
            self.destroy()

    class SleepDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.title('定时休眠')
            self.geometry('480x330')
            self.transient(app.root)
            self.grab_set()
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)

            tk.Label(self, text='到点自动让电脑进入睡眠（可在本窗口或托盘里随时取消）。',
                     bg=BG, fg=MUTED, font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=18, pady=(16, 12))

            entry_font = ('Microsoft YaHei UI', 11)
            delay = tk.Frame(self, bg=BG)
            delay.grid(row=1, column=0, sticky='w', padx=18)
            tk.Label(delay, text='延时', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 10)).pack(side='left')
            self.minutes_var = tk.StringVar(value='30')
            tk.Entry(delay, textvariable=self.minutes_var, width=6, bd=0,
                     highlightbackground=LINE, highlightthickness=1,
                     font=entry_font).pack(side='left', padx=(8, 6), ipady=4)
            tk.Label(delay, text='分钟后休眠', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 10)).pack(side='left')
            ttk.Button(delay, text='设定', command=self._apply_delay).pack(
                side='left', padx=(12, 0))

            at = tk.Frame(self, bg=BG)
            at.grid(row=2, column=0, sticky='w', padx=18, pady=(12, 0))
            tk.Label(at, text='定时', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 10)).pack(side='left')
            default_at = (datetime.datetime.now() +
                          datetime.timedelta(hours=1)).strftime('%H:%M')
            self.at_var = tk.StringVar(value=default_at)
            tk.Entry(at, textvariable=self.at_var, width=8, bd=0,
                     highlightbackground=LINE, highlightthickness=1,
                     font=entry_font).pack(side='left', padx=(8, 6), ipady=4)
            tk.Label(at, text='（24 小时制 HH:MM，已过就排到明天）',
                     bg=BG, fg='#999999',
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            ttk.Button(at, text='设定', command=self._apply_at).pack(
                side='left', padx=(12, 0))

            self.status_var = tk.StringVar(value='')
            tk.Label(self, textvariable=self.status_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=3, column=0, sticky='w', padx=18, pady=(14, 0))

            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=4, column=0, sticky='ew', padx=18, pady=(16, 16))
            ttk.Button(buttons, text='关闭', command=self.destroy).pack(side='right')
            ttk.Button(buttons, text='取消计划', command=self._cancel).pack(
                side='right', padx=(0, 8))
            ttk.Button(buttons, text='立即休眠', command=self._now).pack(side='left')

            self.bind('<Escape>', lambda _e: self.destroy())
            self._refresh()

        def _refresh(self):
            if self.app._sleep_at is not None:
                self.status_var.set('当前计划：%s 休眠' %
                                    self.app._sleep_at.strftime('%m-%d %H:%M'))
            else:
                self.status_var.set('当前没有休眠计划')

        def _apply_delay(self):
            try:
                self.app.schedule_sleep_after(self.minutes_var.get())
            except ValueError as exc:
                messagebox.showinfo(APP_TITLE, str(exc), parent=self)
                return
            self._refresh()

        def _apply_at(self):
            try:
                self.app.schedule_sleep_at(self.at_var.get())
            except ValueError as exc:
                messagebox.showinfo(APP_TITLE, str(exc), parent=self)
                return
            self._refresh()

        def _cancel(self):
            self.app._cancel_sleep_plan()
            self._refresh()

        def _now(self):
            if not messagebox.askyesno(APP_TITLE, '现在就让电脑进入睡眠？', parent=self):
                return
            self.app.sleep_now()
            self.destroy()

    class VideoQueueDialog(tk.Toplevel):
        """多视频队列：一次丢一批，后台逐条自动分析（同一时间只跑一条，避免显存打架）。"""

        VIDEO_EXTS = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv',
                      '.m4v', '.wmv', '.mpg', '.mpeg')

        def __init__(self, app, whisper_model, vision_model, with_vision,
                     split_points, keep_raw, export_subs=False, bilingual=False,
                     initial_paths=None, auto_start=False):
            super().__init__(app.root)
            self.app = app
            app._video_queue = self
            self.bind('<Destroy>', self._on_destroy, add='+')
            self.whisper_model = whisper_model
            self.vision_model = vision_model
            self.with_vision = with_vision
            self.split_points = split_points
            self.keep_raw = keep_raw
            self.export_subs = export_subs
            self.bilingual = bilingual
            self.initial_paths = list(initial_paths or [])
            self.auto_start = bool(auto_start)
            self.items = {}
            self.errors = []
            self._seq = 0
            self._running = False
            self._stop = False
            self._note = ''

            self.title('视频分析队列')
            self.geometry('780x480')
            self.transient(app.root)
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(2, weight=1)

            self.summary_var = tk.StringVar(value='')
            self._update_summary()
            tk.Label(self, textvariable=self.summary_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=18, pady=(14, 8))
            tk.Label(self, text='可以一次添加多条，队列会一条接一条自动分析；分析时其他页面照常可用。',
                     bg=BG, fg='#999999',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=0, sticky='w', padx=18, pady=(0, 8))

            table = tk.Frame(self, bg=BG)
            table.grid(row=2, column=0, sticky='nsew', padx=18)
            table.rowconfigure(0, weight=1)
            table.columnconfigure(0, weight=1)
            self.tree = ttk.Treeview(table, columns=('name', 'state', 'detail'),
                                     show='headings')
            self.tree.heading('name', text='文件', anchor='w')
            self.tree.heading('state', text='状态', anchor='center')
            self.tree.heading('detail', text='说明', anchor='w')
            self.tree.column('name', width=280, anchor='w')
            self.tree.column('state', width=70, anchor='center')
            self.tree.column('detail', width=340, anchor='w')
            self.tree.tag_configure('skip', foreground='#999999')
            self.tree.tag_configure('fail', foreground='#c62828')
            self.tree.tag_configure('done', foreground='#2e7d32')
            self.tree.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(table, orient='vertical', command=self.tree.yview)
            scroll.grid(row=0, column=1, sticky='ns')
            self.tree.configure(yscrollcommand=scroll.set)

            bar = tk.Frame(self, bg=BG)
            bar.grid(row=3, column=0, sticky='ew', padx=18, pady=(10, 4))
            ttk.Button(bar, text='添加视频…', command=self.add_files).pack(side='left')
            ttk.Button(bar, text='添加文件夹…', command=self.add_folder).pack(
                side='left', padx=(8, 0))
            ttk.Button(bar, text='移除所选', command=self.remove_selected).pack(
                side='left', padx=(8, 0))
            ttk.Button(bar, text='分析设置…',
                       command=lambda: VideoDialog(self.app, standalone=True)).pack(
                side='left', padx=(8, 0))
            ttk.Button(bar, text='关闭', command=self._close).pack(side='right')
            self.start_button = ttk.Button(bar, text='开始', command=self._toggle)
            self.start_button.pack(side='right', padx=(0, 8))

            self.footer = tk.StringVar(value='队列是空的，先添加视频。')
            tk.Label(self, textvariable=self.footer, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=4, column=0, sticky='w', padx=18, pady=(0, 14))

            self.bind('<Escape>', lambda _e: self._close())
            if self.initial_paths:
                self.after(80, self._add_initial)
            else:
                self.after(150, self.add_files)

        # ---------- 队列维护 ----------
        def _already_analyzed(self, path):
            try:
                conn = self.app.store.conn
                row = conn.execute(
                    'select count(*) from items where source=?', (path,)).fetchone()
                if row and row[0]:
                    return True
                name = os.path.basename(path)
                if name:
                    rows = conn.execute(
                        'select count(*) from items where source like ? or source like ?',
                        ('%\\' + name, '%/' + name)).fetchone()
                    return bool(rows and rows[0])
                return False
            except Exception:
                return False

        def _add_path(self, path):
            path = os.path.abspath(path)
            if os.path.splitext(path)[1].lower() not in self.VIDEO_EXTS:
                return False
            try:
                if os.path.getsize(path) < 50 * 1024:
                    return False
            except OSError:
                return False
            for it in self.items.values():
                if it['path'] == path:
                    return False
            resume = video_has_checkpoint(path)
            skip = self._already_analyzed(path) and not resume
            self._seq += 1
            iid = 'v%d' % self._seq
            state = '跳过' if skip else '等待'
            detail = ('已分析过，自动跳过' if skip
                      else ('有断点，继续上次进度' if resume else ''))
            self.items[iid] = {'path': path, 'state': state, 'detail': detail}
            self.tree.insert('', 'end', iid=iid, values=(
                os.path.basename(path), state, detail),
                tags=('skip',) if skip else ())
            self._save_queue()
            return not skip

        def _save_queue(self):
            """把还没跑完的队列写到 视频队列.json，下次打开程序自动接着跑。"""
            items = []
            for it in self.items.values():
                state = it.get('state') or ''
                if state in ('完成', '跳过'):
                    continue
                if state == '运行中':
                    state = '等待'
                items.append({'path': it.get('path') or '', 'state': state,
                              'detail': it.get('detail') or ''})
            try:
                path = os.path.join(HERE, '视频队列.json')
                tmp = path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump({'items': items}, fh, ensure_ascii=False, indent=1)
                os.replace(tmp, path)
            except Exception:
                pass

        def add_files(self):
            picked = filedialog.askopenfilenames(
                parent=self, title='选择视频文件（可多选）',
                filetypes=[('视频文件', '*.mp4 *.mkv *.mov *.avi *.webm *.flv '
                                        '*.m4v *.ts *.wmv *.mpg *.mpeg'),
                           ('所有文件', '*.*')])
            added = 0
            skipped = 0
            for path in list(picked or ()):
                if self._add_path(path):
                    added += 1
                else:
                    skipped += 1
            if added or skipped:
                self._note = '已添加 %d 条%s。' % (
                    added, ('，忽略了 %d 个非视频/重复文件' % skipped) if skipped else '')
                self._refresh_footer()

        def _lookup_download_url(self, path):
            try:
                with open(os.path.join(HERE, '已下载.json'), 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                target = os.path.normcase(os.path.abspath(path))
                for url, info in (data or {}).items():
                    stored = (info or {}).get('path') or ''
                    if stored and os.path.normcase(os.path.abspath(stored)) == target:
                        return url
            except Exception:
                pass
            return ''

        def _finalize_file(self, path, title=''):
            if not path or not os.path.isfile(path):
                return ''
            if not bool(self.app.settings.get('delete_video_after_analyze', True)):
                return ''
            url = self._lookup_download_url(path)
            if not url:
                return ''
            try:
                record_path = os.path.join(HERE, '已分析链接.json')
                try:
                    with open(record_path, 'r', encoding='utf-8') as fh:
                        data = json.load(fh)
                    if not isinstance(data, dict):
                        data = {}
                except Exception:
                    data = {}
                data[os.path.basename(path)] = {
                    'url': url,
                    'file': os.path.basename(path),
                    'title': (title or '')[:80],
                    'deleted_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                }
                with open(record_path, 'w', encoding='utf-8') as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=2)
                os.remove(path)
                return '视频已删除，链接已保留'
            except Exception:
                return ''

        def _update_summary(self):
            s = self.app.settings
            _wk, _wm = task_model(s, 'whisper')
            whisper = _wm if (_wk == 'whisper' and _wm) else str(s.get('whisper_model') or self.whisper_model)
            _vk, _vm = task_model(s, 'vision')
            vision = _vm if (_vk in ('local', 'api') and _vm) else str(s.get('vision_model') or self.vision_model)
            with_vision = bool(s.get('video_with_vision', self.with_vision))
            split_points = bool(s.get('video_split', self.split_points))
            keep_raw = bool(s.get('video_keep_raw', self.keep_raw))
            export_subs = bool(s.get('video_subs', self.export_subs))
            bilingual = bool(s.get('video_bilingual', self.bilingual))
            sub_text = '关' if not export_subs else ('双语' if bilingual else 'SRT/VTT')
            text = '语音 %s · 画面 %s · 画面分析%s · 拆知识点%s · 原文%s · 字幕%s' % (
                whisper, vision if with_vision else '—',
                '开' if with_vision else '关',
                '开' if split_points else '关',
                '开' if keep_raw else '关', sub_text)
            try:
                self.summary_var.set(text)
            except Exception:
                pass

        def _on_destroy(self, event=None):
            try:
                if event is not None and event.widget is not self:
                    return
                if getattr(self.app, '_video_queue', None) is self:
                    self.app._video_queue = None
            except Exception:
                pass

        def add_paths(self, paths, auto_start=False):
            added = 0
            for path in paths:
                if self._add_path(path):
                    added += 1
            if added:
                self._note = '已加入 %d 条下载好的视频。' % added
                self._refresh_footer()
            if auto_start and added and not self._running:
                self.after(300, self._toggle)
            return added

        def _add_initial(self):
            added = 0
            for path in self.initial_paths:
                if self._add_path(path):
                    added += 1
            self.initial_paths = []
            if added:
                self._note = '已加入 %d 条下载好的视频。' % added
                self._refresh_footer()
                if self.auto_start:
                    self.after(400, self._toggle)

        def add_folder(self):
            folder = filedialog.askdirectory(parent=self, title='选择装着视频的文件夹')
            if not folder:
                return
            added = 0
            for root_dir, _dirs, files in os.walk(folder):
                for name in sorted(files):
                    if name.lower().endswith(self.VIDEO_EXTS):
                        if self._add_path(os.path.join(root_dir, name)):
                            added += 1
            self._note = '从文件夹添加了 %d 条。' % added
            self._refresh_footer()

        def remove_selected(self):
            removed = 0
            for iid in list(self.tree.selection()):
                it = self.items.get(iid)
                if it and it['state'] == '运行中':
                    continue
                if it:
                    del self.items[iid]
                self.tree.delete(iid)
                removed += 1
            if removed:
                self._note = '移除了 %d 条。' % removed
                self._refresh_footer()
                self._save_queue()

        # ---------- 运行 ----------
        def _toggle(self):
            if self._running:
                self._stop = True
                self._note = '已请求停止：当前这条做完就停，剩下的留在队列里。'
                self.start_button.configure(text='停止中…')
                self._refresh_footer()
                return
            if not any(it['state'] == '等待' for it in self.items.values()):
                messagebox.showinfo(APP_TITLE, '队列里没有等待处理的视频。', parent=self)
                return
            self._running = True
            self._stop = False
            self.errors = []
            self._update_summary()
            self._note = '开始分析…'
            self.start_button.configure(text='停止')
            self._refresh_footer()
            threading.Thread(target=self._worker, daemon=True).start()

        def _next_waiting(self):
            for iid, it in list(self.items.items()):
                if it['state'] == '等待':
                    return iid
            return None

        def _worker(self):
            while not self._stop:
                iid = self._next_waiting()
                if iid is None:
                    break
                it = self.items.get(iid)
                if not it:
                    continue
                path = it['path']

                def progress(text, _iid=iid):
                    self._ui(self._set_state, _iid, '运行中', text)

                self._ui(self._set_state, iid, '运行中', '开始…')
                try:
                    s = self.app.settings
                    self._ui(self._update_summary)
                    result = analyze_video(
                        self.app.store, self.app.ollama, path,
                        with_vision=bool(s.get('video_with_vision', self.with_vision)),
                        progress=progress,
                        whisper_model=str(s.get('whisper_model') or self.whisper_model),
                        vision_model=str(s.get('vision_model') or self.vision_model),
                        split_points=bool(s.get('video_split', self.split_points)),
                        keep_raw=bool(s.get('video_keep_raw', self.keep_raw)),
                        export_subs=bool(s.get('video_subs', self.export_subs)),
                        bilingual=bool(s.get('video_bilingual', self.bilingual)))
                    total = len(result.get('points') or []) + (
                        1 if result.get('item_id') else 0)
                    lang = result.get('language') or ''
                    detail = '新增 %d 条%s' % (total, (' · %s' % lang) if lang else '')
                    if result.get('subtitles'):
                        detail += ' · 字幕'
                    if result.get('subtitle_error'):
                        detail += ' · 字幕部分失败' 
                    note = self._finalize_file(path, result.get('title') or '')
                    if note:
                        detail += ' · ' + note
                    self._ui(self._set_state, iid, '完成', detail)
                except Exception as exc:
                    self.errors.append('%s：%s' % (os.path.basename(path), exc))
                    self._ui(self._set_state, iid, '失败', str(exc)[:180])
            self._ui(self._finish)

        def _ui(self, fn, *args):
            try:
                self.after(0, lambda: fn(*args))
            except Exception:
                try:
                    fn(*args)
                except Exception:
                    pass

        def _alive(self):
            try:
                return bool(self.winfo_exists())
            except Exception:
                return False

        def _set_state(self, iid, state, detail):
            if not self._alive():
                return
            it = self.items.get(iid)
            if not it:
                return
            it['state'] = state
            it['detail'] = detail
            tag = 'fail' if state == '失败' else ('done' if state == '完成' else '')
            try:
                self.tree.item(iid, values=(os.path.basename(it['path']), state, detail),
                               tags=(tag,) if tag else ())
                self.tree.see(iid)
            except Exception:
                pass
            if state in ('完成', '失败'):
                self._refresh_footer()
            self._save_queue()

        def _counts(self):
            c = {'等待': 0, '运行中': 0, '完成': 0, '失败': 0}
            for it in self.items.values():
                if it['state'] in c:
                    c[it['state']] += 1
            return c

        def _refresh_footer(self):
            if not self._alive():
                return
            c = self._counts()
            text = '共 %d 条 · 等待 %d · 完成 %d · 失败 %d' % (
                len(self.items), c['等待'], c['完成'], c['失败'])
            if self._note:
                text = self._note + '　' + text
            self.footer.set(text)

        def _finish(self):
            if not self._alive():
                try:
                    self.app.root.after(0, self.app.after_change)
                except Exception:
                    pass
                return
            self._running = False
            self._stop = False
            self.start_button.configure(text='开始')
            c = self._counts()
            text = '视频分析完成：完成 %d 条，失败 %d 条。' % (c['完成'], c['失败'])
            self._note = text
            self._refresh_footer()
            try:
                self.app.set_status(text)
                self.app._notify_tray('视频分析', text)
                self.app.after_change()
            except Exception:
                pass
            self._save_queue()
            if self.errors:
                messagebox.showwarning(APP_TITLE, text + '\n\n' +
                                       '\n'.join(self.errors[:5]), parent=self)

        def _close(self):
            if self._running:
                if not messagebox.askyesno(APP_TITLE,
                                           '队列还在跑，停止并关闭窗口？\n'
                                           '（当前这条视频会做完再停）', parent=self):
                    return
                self._stop = True
            self.destroy()

    class VideoDialog(tk.Toplevel):
        def __init__(self, app, standalone=False):
            super().__init__(app.root)
            self.app = app
            self.standalone = standalone
            try:
                app.settings.update(load_settings())
            except Exception:
                pass
            self.title('视频分析')
            self.geometry('620x540')
            self.transient(app.root)
            self.grab_set()
            self.configure(bg=BG)
            self.columnconfigure(1, weight=1)
            settings = app.settings
            self.whisper_var = tk.StringVar(
                value=str(settings.get('whisper_model') or 'small'))
            self.vision_var = tk.StringVar(
                value=str(settings.get('vision_model') or 'qwen3-vl:8b-instruct'))
            self.vision_on = tk.BooleanVar(value=bool(settings.get('video_with_vision', True)))

            ttk.Label(self, text='选择识别模型，然后选视频文件',
                      foreground=MUTED).grid(row=0, column=0, columnspan=2,
                                             sticky='w', padx=18, pady=(16, 10))
            tk.Label(self, text='语音模型', bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=0, sticky='w', padx=(18, 10), pady=6)
            self.whisper_box = ttk.Combobox(
                self, textvariable=self.whisper_var,
                values=('tiny', 'base', 'small', 'medium', 'large-v3', 'large-v3-turbo'),
                state='readonly', width=20)
            self.whisper_box.grid(row=1, column=1, sticky='w', padx=(0, 18), pady=6)
            tk.Label(self, text='画面模型', bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=2, column=0, sticky='w', padx=(18, 10), pady=6)
            vision_values = [n for n in installed_ollama_models(app)
                             if not any(k in n.lower() for k in EMBED_NAME_HINTS)]
            _saved_vision = str(settings.get('vision_model') or '').strip()
            if _saved_vision and _saved_vision not in vision_values:
                vision_values.insert(0, _saved_vision)
            for _preset in ('qwen3-vl:8b-instruct', 'qwen3-vl:4b-instruct',
                            'qwen3-vl:32b', 'qwen3-vl:fixed'):
                if _preset not in vision_values:
                    vision_values.append(_preset)
            api_vis_model = str(settings.get('api_vision_model') or '').strip()
            if api_vis_model:
                vision_values = ['API · ' + api_vis_model] + vision_values
                if settings.get('video_vision_api'):
                    self.vision_var.set('API · ' + api_vis_model)
            self.vision_box = ttk.Combobox(
                self, textvariable=self.vision_var,
                values=vision_values,
                state='readonly', width=24)
            self.vision_box.grid(row=2, column=1, sticky='w', padx=(0, 18), pady=6)
            ttk.Checkbutton(self, text='同时做画面分析', variable=self.vision_on).grid(
                row=3, column=0, columnspan=2, sticky='w', padx=18, pady=(8, 0))
            self.split_var = tk.BooleanVar(value=bool(settings.get('video_split', True)))
            ttk.Checkbutton(self, text='拆成知识点并自动分类入库',
                            variable=self.split_var).grid(
                row=4, column=0, columnspan=2, sticky='w', padx=18, pady=(6, 0))
            self.raw_var = tk.BooleanVar(value=bool(settings.get('video_keep_raw', False)))
            ttk.Checkbutton(self, text='另外保留完整转写原文',
                            variable=self.raw_var).grid(
                row=5, column=0, columnspan=2, sticky='w', padx=18, pady=(6, 0))
            self.subs_var = tk.BooleanVar(value=bool(settings.get('video_subs', True)))
            ttk.Checkbutton(self, text='导出 SRT / VTT 字幕（存到视频旁边）',
                            variable=self.subs_var).grid(
                row=6, column=0, columnspan=2, sticky='w', padx=18, pady=(6, 0))
            self.bi_var = tk.BooleanVar(value=bool(settings.get('video_bilingual', False)))
            ttk.Checkbutton(self, text='生成双语字幕（用当前对话模型译成中文）',
                            variable=self.bi_var).grid(
                row=7, column=0, columnspan=2, sticky='w', padx=18, pady=(6, 0))
            self.api_var = tk.BooleanVar(value=bool(settings.get('video_use_api', True)))
            ttk.Checkbutton(self, text='用云端 API 提取知识点（在「API 设置」里配好）',
                            variable=self.api_var).grid(
                row=8, column=0, columnspan=2, sticky='w', padx=18, pady=(6, 0))
            tk.Label(self, text='模型选择会记住；首次使用新模型会自动下载（hf-mirror）。',
                     bg=BG, fg='#999999', font=('Microsoft YaHei UI', 9)).grid(
                row=9, column=0, columnspan=2, sticky='w', padx=18, pady=(8, 0))
            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=10, column=0, columnspan=2, sticky='ew',
                         padx=18, pady=(14, 16))
            if standalone:
                ttk.Button(buttons, text='保存设置', command=self._save_only).pack(side='left')
            else:
                ttk.Button(buttons, text='选择视频并开始', command=self.start).pack(side='left')
            ttk.Button(buttons, text='取消', command=self.destroy).pack(side='right')
            self.bind('<Escape>', lambda _e: self.destroy())

        def _save_only(self):
            settings = self.app.settings
            settings['whisper_model'] = self.whisper_var.get().strip() or 'small'
            chosen_vision = self.vision_var.get().strip()
            settings['video_vision_api'] = chosen_vision.startswith('API ·')
            if chosen_vision.startswith('API ·'):
                chosen_vision = str(settings.get('api_vision_model') or '')
            settings['vision_model'] = chosen_vision or 'qwen3-vl:8b-instruct'
            settings['video_use_api'] = bool(self.api_var.get())
            settings['video_with_vision'] = bool(self.vision_on.get())
            settings['video_split'] = bool(self.split_var.get())
            settings['video_keep_raw'] = bool(self.raw_var.get())
            settings['video_subs'] = bool(self.subs_var.get())
            settings['video_bilingual'] = bool(self.bi_var.get())
            save_settings(settings)
            self.destroy()

        def start(self):
            whisper = self.whisper_var.get().strip() or 'small'
            vision = self.vision_var.get().strip() or 'qwen3-vl:8b-instruct'
            self.app.settings['whisper_model'] = whisper
            self.app.settings['video_vision_api'] = vision.startswith('API ·')
            if vision.startswith('API ·'):
                vision = str(self.app.settings.get('api_vision_model') or '')
            self.app.settings['vision_model'] = vision or 'qwen3-vl:8b-instruct'
            self.app.settings['video_use_api'] = bool(self.api_var.get())
            self.app.settings['video_with_vision'] = bool(self.vision_on.get())
            self.app.settings['video_split'] = bool(self.split_var.get())
            self.app.settings['video_keep_raw'] = bool(self.raw_var.get())
            self.app.settings['video_subs'] = bool(self.subs_var.get())
            self.app.settings['video_bilingual'] = bool(self.bi_var.get())
            save_settings(self.app.settings)
            with_vision = bool(self.vision_on.get())
            split_points = bool(self.split_var.get())
            keep_raw = bool(self.raw_var.get())
            export_subs = bool(self.subs_var.get())
            bilingual = export_subs and bool(self.bi_var.get())
            self.destroy()
            VideoQueueDialog(self.app, whisper_model=whisper,
                             vision_model=vision,
                             with_vision=with_vision,
                             split_points=split_points,
                             keep_raw=keep_raw,
                             export_subs=export_subs,
                             bilingual=bilingual)

    class DouyinFavDialog(tk.Toplevel):
        """用抖音官方 CLI 读「我的收藏」，新收藏自动下载并分析。"""

        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.title('同步抖音收藏')
            self.geometry('600x680')
            self.transient(app.root)
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self._busy = False
            self._qr_img = None
            self._seen = {}
            self._load_seen()

            self.status_var = tk.StringVar(
                value='先点「扫码登录」，用抖音 App 扫一扫授权（登录态约 1 天有效）。')
            tk.Label(self, textvariable=self.status_var, bg=BG, fg=MUTED,
                     wraplength=470, justify='left',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=18, pady=(14, 8))
            self.qr_label = tk.Label(self, bg=BG)
            self.qr_label.grid(row=1, column=0, pady=4)
            opt = tk.Frame(self, bg=BG)
            opt.grid(row=2, column=0, sticky='ew', padx=18, pady=(8, 0))
            tk.Label(opt, text='保存到', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.dir_var = tk.StringVar(value=str(
                app.settings.get('fetch_dir')
                or os.path.join(HERE, '视频下载')))
            tk.Entry(opt, textvariable=self.dir_var, width=38, bd=0,
                     highlightbackground=LINE, highlightthickness=1,
                     font=('Microsoft YaHei UI', 9)).pack(
                side='left', padx=(6, 4), ipady=3)
            ttk.Button(opt, text='选择…', width=6, command=self._pick_dir).pack(side='left')
            opt_name = tk.Frame(self, bg=BG)
            opt_name.grid(row=3, column=0, sticky='ew', padx=18, pady=(6, 0))
            tk.Label(opt_name, text='文件名', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.name_var = tk.StringVar(value=str(app.settings.get('fav_name') or ''))
            tk.Entry(opt_name, textvariable=self.name_var, width=22, bd=0,
                     highlightbackground=LINE, highlightthickness=1,
                     font=('Microsoft YaHei UI', 9)).pack(
                side='left', padx=(6, 8), ipady=3)
            tk.Label(opt_name, text='可选，留空=用原视频标题；多条新收藏自动加 _1、_2…',
                     bg=BG, fg='#999999', font=('Microsoft YaHei UI', 9)).pack(side='left')
            opt2 = tk.Frame(self, bg=BG)
            opt2.grid(row=4, column=0, sticky='ew', padx=18, pady=(6, 0))
            self.auto_var = tk.BooleanVar(
                value=bool(app.settings.get('fetch_auto_queue', True)))
            ttk.Checkbutton(opt2, text='下载后加入分析队列（不勾选则只下载，不自动分析）',
                            variable=self.auto_var,
                            command=self._save_options).pack(side='left')
            bar = tk.Frame(self, bg=BG)
            bar.grid(row=5, column=0, sticky='ew', padx=18, pady=(10, 16))
            ttk.Button(bar, text='扫码登录', command=self.login).pack(side='left')
            ttk.Button(bar, text='切换账号',
                       command=lambda: self.login(True)).pack(side='left', padx=(8, 0))
            ttk.Button(bar, text='同步收藏并分析',
                       command=self.sync).pack(side='left', padx=(8, 0))
            ttk.Button(bar, text='关闭', command=self.destroy).pack(side='right')
            self.bind('<Escape>', lambda _e: self.destroy())
            self.after(300, self._show_login_status)

        def _pick_dir(self):
            chosen = filedialog.askdirectory(parent=self, title='保存到哪个文件夹',
                                             initialdir=self.dir_var.get() or None)
            if chosen:
                self.dir_var.set(chosen)
                self._save_options()

        def _save_options(self):
            folder = self.dir_var.get().strip() or os.path.join(
                HERE, '视频下载')
            self.app.settings['fetch_dir'] = folder
            self.app.settings['fetch_auto_queue'] = bool(self.auto_var.get())
            self.app.settings['fav_name'] = clean_download_base_name(self.name_var.get())
            save_settings(self.app.settings)

        def _show_login_status(self):
            def work():
                try:
                    code, data, out, err = self._run(['auth', 'status'])
                    info = (data or {}).get('data') or {}
                    logged = bool(info.get('logged_in'))
                    oid = str(info.get('open_id') or '')
                except Exception:
                    logged, oid = False, ''
                if logged:
                    msg = '已登录（账号 %s…）。要换账号点「切换账号」。' % (oid[-6:] or '?')
                else:
                    msg = '未登录，点「扫码登录」，用抖音 App 扫一扫。'
                self.app.root.after(0, lambda: self.status_var.set(msg))
            threading.Thread(target=work, daemon=True).start()

        def _cli(self):
            exe = os.path.join(HERE, 'bin', 'douyin-open-cli.exe')
            if not os.path.isfile(exe):
                raise RuntimeError('没找到 bin\\douyin-open-cli.exe')
            return exe

        def _run(self, args, timeout=180):
            proc = subprocess.run([self._cli()] + args, capture_output=True,
                                  text=True, encoding='utf-8', errors='replace',
                                  creationflags=CREATE_NO_WINDOW, timeout=timeout)
            out = (proc.stdout or '').strip()
            try:
                data = json.loads(out)
            except Exception:
                data = None
            return proc.returncode, data, out, (proc.stderr or '')

        def _load_seen(self):
            try:
                path = os.path.join(HERE, '已同步收藏.json')
                with open(path, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                self._seen = data if isinstance(data, dict) else {}
            except Exception:
                self._seen = {}

        def _save_seen(self):
            try:
                path = os.path.join(HERE, '已同步收藏.json')
                with open(path, 'w', encoding='utf-8') as fh:
                    json.dump(self._seen, fh, ensure_ascii=False, indent=2)
            except Exception:
                pass

        def login(self, force=False):
            if self._busy:
                return
            self._busy = True
            self.status_var.set('获取二维码…' if not force else '正在切换账号，获取二维码…')
            args = ['auth', 'login', '--begin']
            if force:
                args.append('--force')

            def work():
                try:
                    code, data, out, err = self._run(args)
                    self.app.root.after(0, lambda: self._after_begin(code, data, out, err))
                except Exception as exc:
                    self.app.root.after(0, lambda: self._fail(str(exc)))
            threading.Thread(target=work, daemon=True).start()

        def _after_begin(self, code, data, out, err):
            info = (data or {}).get('data') or {}
            status = info.get('status')
            qr = info.get('qr_image_path') or ''
            if status == 'success':
                self._busy = False
                self.status_var.set('已登录（约 1 天有效），可以点「同步收藏并分析」。')
                return
            if status == 'pending' and qr and os.path.isfile(qr):
                try:
                    from PIL import Image, ImageTk
                    img = Image.open(qr)
                    img.thumbnail((320, 320))
                    self._qr_img = ImageTk.PhotoImage(img)
                    self.qr_label.configure(image=self._qr_img)
                except Exception:
                    self.status_var.set('二维码文件：%s' % qr)
                self.status_var.set('请用抖音「扫一扫」扫描二维码，完成后会自动检测。')
                self._poll_login()
                return
            self._busy = False
            self.status_var.set('登录失败：%s' % (out or err or '未知错误')[:150])

        def _poll_login(self):
            def work():
                try:
                    code, data, out, err = self._run(['auth', 'login', '--complete'])
                    status = ((data or {}).get('data') or {}).get('status')
                except Exception as exc:
                    self.app.root.after(0, lambda: self.status_var.set(
                        '登录检查失败：%s（2 秒后重试）' % str(exc)[:80]))
                    self.app.root.after(2500, self._poll_login)
                    return
                if status == 'success':
                    self.app.root.after(0, self._login_ok)
                elif status == 'pending':
                    self.app.root.after(2500, self._poll_login)
                else:
                    self.app.root.after(0, lambda: self.status_var.set(
                        '登录未完成：%s' % (out or err or '')[:120]))
            threading.Thread(target=work, daemon=True).start()

        def _login_ok(self):
            self._busy = False
            try:
                self.qr_label.configure(image='')
            except Exception:
                pass
            self.status_var.set('登录成功。点「同步收藏并分析」。')

        def _fail(self, text):
            self._busy = False
            self.status_var.set('出错：%s' % str(text)[:150])

        @staticmethod
        def _collect_entries(data):
            """从收藏接口返回里取 (视频id, 描述/标题)。"""
            entries = []

            def walk(obj):
                if isinstance(obj, dict):
                    base = obj.get('BaseInfo')
                    if isinstance(base, dict):
                        ident = str(base.get('Id') or '')
                        if ident.isdigit():
                            desc = str(base.get('Desc') or base.get('ItemTitle') or '')
                            entries.append((ident, desc))
                    for value in obj.values():
                        if isinstance(value, (dict, list)):
                            walk(value)
                elif isinstance(obj, list):
                    for it in obj:
                        walk(it)

            walk(data or {})
            return entries

        @staticmethod
        def _collect_ids(data):
            ids = []
            def add(value):
                text = str(value)
                if text.isdigit() and text not in ids:
                    ids.append(text)
            def walk(obj):
                if isinstance(obj, dict):
                    for key, value in obj.items():
                        lk = key.lower()
                        if lk == 'itemids' and isinstance(value, list):
                            for item in value:
                                add(item)
                        elif lk in ('item_id', 'aweme_id', 'id'):
                            add(value)
                        walk(value)
                elif isinstance(obj, list):
                    for item in obj:
                        walk(item)
            walk(data or {})
            return ids

        def sync(self):
            if self._busy:
                return
            folder = self.dir_var.get().strip() or os.path.join(
                HERE, '视频下载')
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as exc:
                messagebox.showerror(APP_TITLE, '保存目录不可用：%s' % exc, parent=self)
                return
            name_base = clean_download_base_name(self.name_var.get())
            if self.name_var.get().strip() and not name_base:
                messagebox.showinfo(
                    APP_TITLE, '文件名无效：请换一个名字（不能含 \\ / : * ? " < > |）。',
                    parent=self)
                return
            self.dir_var.set(folder)
            self._save_options()
            self._busy = True
            self.status_var.set('拉取收藏列表…')

            def work():
                try:
                    code, data, out, err = self._run(['auth', 'status'])
                    logged = bool(((data or {}).get('data') or {}).get('logged_in'))
                    if not logged:
                        self.app.root.after(0, lambda: self._fail(
                            '未登录：请先点「扫码登录」，用抖音扫码后再同步'))
                        return
                    try:
                        limit = int(self.app.settings.get('fav_sync_limit') or 200)
                    except (TypeError, ValueError):
                        limit = 200
                    all_ids = []
                    desc_by_id = {}
                    max_time = 0
                    pages = 0
                    while pages < 20 and len(all_ids) < limit:
                        args = ['user', 'favorites', '--count', '30']
                        if max_time:
                            args += ['--max-time', str(max_time)]
                        code, data, out, err = self._run(args)
                        entries = self._collect_entries(data)
                        if not entries:
                            entries = [(vid, '') for vid in self._collect_ids(data)]
                        if not entries:
                            break
                        for vid, desc in entries:
                            if vid not in all_ids:
                                all_ids.append(vid)
                            if desc and vid not in desc_by_id:
                                desc_by_id[vid] = desc
                        info = ((data or {}).get('data') or {}).get('data') or {}
                        cursor = info.get('Cursor') or 0
                        has_more = bool(info.get('HasMore'))
                        if not has_more or not cursor or int(cursor) == max_time:
                            break
                        max_time = int(cursor)
                        pages += 1
                        self.app.root.after(0, lambda n=len(all_ids): self.status_var.set(
                            '已拉取 %d 条收藏…' % n))
                except Exception as exc:
                    self.app.root.after(0, lambda: self._fail(str(exc)))
                    return
                ids = all_ids
                if not ids:
                    self.app.root.after(0, lambda: self._fail(
                        '没有读到收藏（收藏列表为空，或接口返回异常）'))
                    return
                new_ids = [i for i in ids if i not in self._seen]
                if not new_ids:
                    self.app.root.after(0, lambda: self._done([], len(ids)))
                    return
                known_titles = known_video_titles(self.app.store)
                files = []
                already = 0
                for index, vid in enumerate(new_ids, 1):
                    url = 'https://www.douyin.com/video/%s' % vid
                    desc = desc_by_id.get(vid, '')
                    if desc and video_title_known(desc, known_titles):
                        already += 1
                        self._seen[vid] = '已导入'
                        self._save_seen()
                        self.app.root.after(
                            0, lambda i=index, n=len(new_ids): self.status_var.set(
                                '跳过 %d/%d：仓库里已有这个视频' % (i, n)))
                        continue
                    def prog(text, i=index, n=len(new_ids)):
                        self.app.root.after(0, lambda: self.status_var.set(
                            '下载 %d/%d：%s' % (i, n, text)))
                    try:
                        out_base = ''
                        if name_base:
                            out_base = (name_base if len(new_ids) == 1
                                        else '%s_%d' % (name_base, index))
                            out_base = unique_download_base(folder, out_base)
                        title, path = douyin_download(url, folder, progress=prog,
                                                      base_name=out_base or None)
                        if title and not desc and video_title_known(title, known_titles):
                            already += 1
                            try:
                                os.remove(path)
                            except Exception:
                                pass
                            self._seen[vid] = '已导入'
                            self._save_seen()
                            continue
                        self._record_download(url, path)
                        files.append(path)
                        self._seen[vid] = path
                        self._save_seen()
                    except Exception as exc:
                        text = str(exc)
                        if text.startswith('抖音图文：'):
                            payload = text[len('抖音图文：'):]
                            head, _, body = payload.partition('\n')
                            pic_title = (head or '抖音图文').strip()[:80] or '抖音图文'
                            pic_body = (body or head or pic_title).strip()
                            try:
                                self.app.store.add_item(
                                    pic_title, pic_body[:20000], None,
                                    ['图文', '待整理'], source=url)
                                self._seen[vid] = '图文已存收件箱'
                                self._save_seen()
                                already += 1
                                self.app.root.after(
                                    0, lambda t=pic_title: self.app.after_change(
                                        '图文已存入收件箱：%s' % t[:30]))
                                self.app.root.after(
                                    0, lambda i=index, n=len(new_ids):
                                    self.status_var.set(
                                        '跳过 %d/%d：图文帖已存入收件箱' % (i, n)))
                            except Exception as store_exc:
                                self.app.root.after(
                                    0, lambda e=str(store_exc)[:60]:
                                    self.status_var.set('图文存入失败：%s' % e))
                        else:
                            self.app.root.after(
                                0, lambda e=text[:80]: self.status_var.set(
                                    '跳过 1 条：%s' % e))
                self.app.root.after(0, lambda: self._done(files, len(ids), already, folder))

            threading.Thread(target=work, daemon=True).start()

        def _record_download(self, url, path):
            try:
                record_path = os.path.join(HERE, '已下载.json')
                try:
                    with open(record_path, 'r', encoding='utf-8') as fh:
                        data = json.load(fh)
                    if not isinstance(data, dict):
                        data = {}
                except Exception:
                    data = {}
                data[url] = {'path': path,
                             'time': time.strftime('%Y-%m-%d %H:%M:%S')}
                with open(record_path, 'w', encoding='utf-8') as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=2)
            except Exception:
                pass

        def _done(self, files, total, already=0, folder=''):
            self._busy = False
            if not files:
                extra = ('，其中 %d 条仓库里已有' % already) if already else ''
                self.status_var.set('没有新收藏需要下载（共 %d 条收藏%s）。'
                                    % (total, extra))
                return
            if not self.auto_var.get():
                self.status_var.set(
                    '已下载 %d 条新收藏，保存在：%s（未加入分析队列，可用「分析视频文件夹」手动分析）'
                    % (len(files), folder or os.path.dirname(files[0])))
                return
            self.status_var.set('已下载 %d 条新收藏，正在加入分析队列…' % len(files))
            try:
                s = self.app.settings
                VideoQueueDialog(
                    self.app,
                    whisper_model=str(s.get('whisper_model') or 'small'),
                    vision_model=str(s.get('vision_model')
                                     or 'qwen3-vl:8b-instruct'),
                    with_vision=bool(s.get('video_with_vision', True)),
                    split_points=bool(s.get('video_split', True)),
                    keep_raw=bool(s.get('video_keep_raw', False)),
                    export_subs=bool(s.get('video_subs', True)),
                    bilingual=bool(s.get('video_bilingual', False)),
                    initial_paths=files, auto_start=True)
                self.status_var.set('已加入分析队列。')
            except Exception as exc:
                self.status_var.set('加入队列失败：%s' % str(exc)[:100])

    class VideoFetchDialog(tk.Toplevel):
        """从视频平台链接获取视频（yt-dlp 本地下载，可自动加入分析队列）。"""

        COOKIE_MAP = {'不用': None, 'Chrome': 'chrome', 'Edge': 'edge', 'Firefox': 'firefox'}

        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self._running = False
            self._stop = False
            self._rows = {}
            self._seq = 0
            self._fail_counts = {}
            self._load_fails()
            self._done_map = {}
            self._load_done()

            self.title('视频获取')
            self.geometry('860x620')
            self.transient(app.root)
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(5, weight=1)

            tk.Label(self, text='粘贴视频链接，一行一个；整段分享文本也行，可一次粘多条，按顺序批量下载。',
                     bg=BG, fg=MUTED, font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, sticky='w', padx=18, pady=(14, 6))

            box = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            box.grid(row=1, column=0, sticky='ew', padx=18)
            box.columnconfigure(0, weight=1)
            self.url_text = tk.Text(box, height=5, wrap='word', bd=0, highlightthickness=0,
                                    bg=CARD, fg='#222222', font=('Microsoft YaHei UI', 10),
                                    padx=10, pady=8)
            self.url_text.grid(row=0, column=0, sticky='nsew')
            try:
                clip = self.clipboard_get()
                if isinstance(clip, str) and clip.strip().startswith('http'):
                    self.url_text.insert('1.0', clip.strip() + '\n')
            except Exception:
                pass

            line1 = tk.Frame(self, bg=BG)
            line1.grid(row=2, column=0, sticky='ew', padx=18, pady=(10, 0))
            tk.Label(line1, text='保存到', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.dir_var = tk.StringVar(value=str(
                app.settings.get('fetch_dir')
                or os.path.join(HERE, '视频下载')))
            tk.Entry(line1, textvariable=self.dir_var, width=50, bd=0,
                     highlightbackground=LINE, highlightthickness=1,
                     font=('Microsoft YaHei UI', 9)).pack(side='left', padx=(6, 4), ipady=4)
            ttk.Button(line1, text='选择…', width=6, command=self._pick_dir).pack(side='left')
            ttk.Button(line1, text='分析设置…',
                       command=lambda: VideoDialog(self.app, standalone=True)).pack(
                side='left', padx=(6, 0))

            line_name = tk.Frame(self, bg=BG)
            line_name.grid(row=3, column=0, sticky='ew', padx=18, pady=(8, 0))
            tk.Label(line_name, text='文件名', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.name_var = tk.StringVar(value=str(app.settings.get('fetch_name') or ''))
            tk.Entry(line_name, textvariable=self.name_var, width=28, bd=0,
                     highlightbackground=LINE, highlightthickness=1,
                     font=('Microsoft YaHei UI', 9)).pack(side='left', padx=(6, 8), ipady=4)
            tk.Label(line_name, text='可选，留空=用原视频标题；多条链接自动加 _1、_2…（都会保留 [KB] 标记）',
                     bg=BG, fg='#999999', font=('Microsoft YaHei UI', 9)).pack(side='left')

            line2 = tk.Frame(self, bg=BG)
            line2.grid(row=4, column=0, sticky='ew', padx=18, pady=(8, 8))
            tk.Label(line2, text='清晰度', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.fmt_var = tk.StringVar(value=str(app.settings.get('fetch_format') or '最高'))
            ttk.Combobox(line2, textvariable=self.fmt_var, width=6, state='readonly',
                         values=('最高', '1080p', '720p', '480p')).pack(side='left', padx=(4, 12))
            tk.Label(line2, text='Cookie', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.cookie_var = tk.StringVar(value=str(app.settings.get('fetch_cookie') or '不用'))
            ttk.Combobox(line2, textvariable=self.cookie_var, width=7, state='readonly',
                         values=tuple(self.COOKIE_MAP)).pack(side='left', padx=(4, 12))
            tk.Label(line2, text='代理', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.proxy_var = tk.StringVar(value=str(app.settings.get('fetch_proxy') or ""))
            tk.Entry(line2, textvariable=self.proxy_var, width=20, bd=0,
                     highlightbackground=LINE, highlightthickness=1,
                     font=('Microsoft YaHei UI', 9)).pack(side='left', padx=(4, 12), ipady=3)
            self.auto_var = tk.BooleanVar(
                value=bool(app.settings.get('fetch_auto_queue', True)))
            ttk.Checkbutton(line2, text='下载后加入分析队列',
                            variable=self.auto_var).pack(side='left')

            table = tk.Frame(self, bg=BG)
            table.grid(row=5, column=0, sticky='nsew', padx=18)
            table.rowconfigure(0, weight=1)
            table.columnconfigure(0, weight=1)
            self.tree = ttk.Treeview(table, columns=('url', 'title', 'state', 'info'),
                                     show='headings', height=9)
            for col, text, width, anchor in (
                    ('url', '链接', 250, 'w'), ('title', '标题', 220, 'w'),
                    ('state', '状态', 70, 'center'), ('info', '信息', 230, 'w')):
                self.tree.heading(col, text=text, anchor=anchor)
                self.tree.column(col, width=width, anchor=anchor)
            self.tree.tag_configure('fail', foreground='#c62828')
            self.tree.tag_configure('done', foreground='#2e7d32')
            self.tree.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(table, orient='vertical', command=self.tree.yview)
            scroll.grid(row=0, column=1, sticky='ns')
            self.tree.configure(yscrollcommand=scroll.set)

            bar = tk.Frame(self, bg=BG)
            bar.grid(row=6, column=0, sticky='ew', padx=18, pady=(10, 4))
            self.start_button = ttk.Button(bar, text='开始下载', command=self._toggle)
            self.start_button.pack(side='left')
            ttk.Button(bar, text='关闭', command=self._close).pack(side='right')

            self.footer = tk.StringVar(
                value='抖音需要 Cookie：选 Edge；YouTube 等被墙站点需要代理。')
            tk.Label(self, textvariable=self.footer, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=7, column=0, sticky='w', padx=18, pady=(0, 14))

            self.bind('<Escape>', lambda _e: self._close())

        def _pick_dir(self):
            chosen = filedialog.askdirectory(parent=self, title='保存到哪个文件夹',
                                             initialdir=self.dir_var.get() or None)
            if chosen:
                self.dir_var.set(chosen)

        def _cookie_browser_running(self):
            name = self.COOKIE_MAP.get(self.cookie_var.get())
            exe = {'edge': 'msedge.exe', 'chrome': 'chrome.exe'}.get(name)
            if not exe:
                return ""
            try:
                out = subprocess.run(
                    ['tasklist', '/FI', 'IMAGENAME eq %s' % exe],
                    capture_output=True, text=True, timeout=10,
                    creationflags=CREATE_NO_WINDOW)
                if exe.lower() in (out.stdout or '').lower():
                    return exe
            except Exception:
                pass
            return ""

        def _collect_urls(self):
            text = self.url_text.get('1.0', 'end-1c')
            urls = []
            for item in re.findall(r'https?://[^\s]+', text):
                item = item.strip().strip("\"'，。；、）】》>")
                if item and item not in urls:
                    urls.append(item)
            if not urls:
                for line in text.splitlines():
                    line = line.strip().strip('"').strip()
                    if not line:
                        continue
                    if '://' not in line:
                        line = 'https://' + line
                    if line not in urls:
                        urls.append(line)
            return urls

        def _toggle(self):
            if self._running:
                self._stop = True
                self.start_button.configure(text='停止中…')
                self.footer.set('已请求停止：当前这条结束后停下。')
                return
            try:
                import yt_dlp  # noqa: F401
            except Exception:
                messagebox.showerror(APP_TITLE,
                                     '没装 yt-dlp。请在 D:\\python3.12 里执行：\n\n'
                                     'D:\\python3.12\\python.exe -m pip install -U yt-dlp\n\n'
                                     '装好后再试。', parent=self)
                return
            urls = self._collect_urls()
            if not urls:
                messagebox.showinfo(APP_TITLE, '先粘贴至少一个视频链接。', parent=self)
                return
            folder = self.dir_var.get().strip()
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as exc:
                messagebox.showerror(APP_TITLE, '保存目录不可用：%s' % exc, parent=self)
                return
            name_base = clean_download_base_name(self.name_var.get())
            if self.name_var.get().strip() and not name_base:
                messagebox.showinfo(
                    APP_TITLE, '文件名无效：请换一个名字（不能含 \\ / : * ? " < > |）。',
                    parent=self)
                return
            busy = ''
            if any('douyin.com' not in u.lower() for u in urls):
                busy = self._cookie_browser_running()
            if busy:
                if not messagebox.askyesno(
                        APP_TITLE,
                        '%s 还在运行，Cookie 数据库被占用，可能读不到 Cookie。\n'
                        '建议先完全退出 %s 再下载。仍然继续吗？' % (busy, busy),
                        parent=self):
                    return
            self.app.settings['fetch_dir'] = folder
            self.app.settings['fetch_format'] = self.fmt_var.get()
            self.app.settings['fetch_cookie'] = self.cookie_var.get()
            self.app.settings['fetch_proxy'] = self.proxy_var.get().strip()
            self.app.settings['fetch_auto_queue'] = bool(self.auto_var.get())
            self.app.settings['fetch_name'] = name_base
            save_settings(self.app.settings)

            self._running = True
            self._stop = False
            self.start_button.configure(text='停止')
            self.footer.set('开始下载 %d 条…' % len(urls))
            pairs = []
            for url in urls:
                self._seq += 1
                iid = 'f%d' % self._seq
                self._rows[iid] = {'url': url, 'state': '等待'}
                shown = url if len(url) <= 70 else url[:67] + '...'
                self.tree.insert("", 'end', iid=iid, values=(shown, "", '等待', ""))
                pairs.append((iid, url))
            threading.Thread(target=self._worker, args=(pairs, folder, name_base),
                             daemon=True).start()

        def _build_opts(self, hook, folder, out_base=''):
            fmt = self.fmt_var.get()
            height = {'最高': None, '1080p': 1080, '720p': 720, '480p': 480}.get(fmt)
            if height:
                selector = 'bv*[height<=%d]+ba/b[height<=%d]/b' % (height, height)
            else:
                selector = 'bv*+ba/b'
            if out_base:
                outtmpl = os.path.join(folder, '[KB] ' + out_base.replace('%', '%%') + '.%(ext)s')
            else:
                outtmpl = os.path.join(folder, '[KB] %(title).150B [%(id)s].%(ext)s')
            opts = {
                'format': selector,
                'merge_output_format': 'mp4',
                'outtmpl': outtmpl,
                'noplaylist': True,
                'windowsfilenames': True,
                'quiet': True,
                'no_warnings': True,
                'noprogress': True,
                'progress_hooks': [hook],
                'retries': 3,
                'fragment_retries': 3,
            }
            cookie = self.COOKIE_MAP.get(self.cookie_var.get())
            if cookie:
                opts['cookiesfrombrowser'] = (cookie,)
            proxy = self.proxy_var.get().strip()
            if proxy:
                opts['proxy'] = proxy
            return opts

        def _make_hook(self, iid):
            import yt_dlp

            def hook(d):
                if self._stop:
                    raise yt_dlp.utils.DownloadCancelled('已停止')
                status = d.get('status')
                if status == 'downloading':
                    total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                    done = d.get('downloaded_bytes') or 0
                    speed = d.get('speed') or 0
                    pct = ('%.0f%%' % (done * 100.0 / total)) if total else '...'
                    info = '%s · %s%s · %s/s' % (
                        pct, self._mb(done), ('/' + self._mb(total)) if total else '',
                        self._mb(speed) if speed else '...')
                    self._ui(self._set_row, iid, '下载中', info)
                elif status == 'finished':
                    self._ui(self._set_row, iid, '处理中', '合并音视频…')
            return hook

        def _locate_file(self, folder, info):
            if not info:
                return ""
            candidates = [info.get('filepath'), info.get('_filename')]
            for item in info.get('requested_downloads') or []:
                candidates.append(item.get('filepath'))
            for path in candidates:
                if path and os.path.isfile(path):
                    return path
            vid = str(info.get("id") or "")
            if vid:
                try:
                    for name in os.listdir(folder):
                        if vid in name and not name.endswith(('.part', '.ytdl')):
                            return os.path.join(folder, name)
                except OSError:
                    pass
            return ""

        def _load_done(self):
            try:
                path = os.path.join(HERE, '已下载.json')
                with open(path, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                self._done_map = data if isinstance(data, dict) else {}
            except Exception:
                self._done_map = {}

        def _save_done(self):
            try:
                path = os.path.join(HERE, '已下载.json')
                with open(path, 'w', encoding='utf-8') as fh:
                    json.dump(self._done_map, fh, ensure_ascii=False, indent=2)
            except Exception:
                pass

        def _load_fails(self):
            try:
                path = os.path.join(HERE, '失败链接.json')
                with open(path, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                self._fail_counts = data if isinstance(data, dict) else {}
            except Exception:
                self._fail_counts = {}

        def _save_fails(self):
            try:
                path = os.path.join(HERE, '失败链接.json')
                with open(path, 'w', encoding='utf-8') as fh:
                    json.dump(self._fail_counts, fh, ensure_ascii=False, indent=2)
            except Exception:
                pass

        def _cooldown_seconds(self):
            try:
                value = int(self.app.settings.get('fetch_cooldown')
                            or os.environ.get('KB_FETCH_COOLDOWN') or 600)
            except (TypeError, ValueError):
                value = 600
            return max(30, value)

        def _settle(self, iid, url, reason):
            count = int(self._fail_counts.get(url, 3))
            self._ui(self._set_row, iid, '沉淀',
                     '失败 %d 次，已放进收件箱（可稍后重试）' % count)

            def write_inbox():
                try:
                    title = '待重试视频：' + url[:60]
                    content = '链接：%s\n\n失败原因：%s' % (
                        url, self._friendly_error(str(reason))[:300])
                    self.app.store.add_item(title, content, None,
                                            ['待重试', '视频'], source=url)
                    self.app.after_change('已沉淀 1 条待重试链接到收件箱')
                except Exception:
                    pass

            self._ui(write_inbox)

        def _try_article(self, url, iid):
            try:
                title, body = fetch_article(url)
            except Exception:
                return False
            if len(body) < 200:
                return False
            self._ui(self._save_article_item, iid, url, title, body, ['文章', '链接'])
            return True

        def _save_article_item(self, iid, url, title, body, tags):
            try:
                self.app.store.add_item((title or url)[:80], body[:20000], None,
                                        tags, source=url)
                self.app.after_change('已存入收件箱：%s' % (title or url)[:30])
                self._set_done(iid, (title or url)[:40],
                               '已存入收件箱（%d 字）' % len(body))
            except Exception:
                self._set_row(iid, '失败', '存入收件箱失败')

        def _download_with_ytdlp(self, iid, url, folder, out_base=''):
            import yt_dlp
            opts = self._build_opts(self._make_hook(iid), folder, out_base)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            title = (info or {}).get('title') or ""
            path = self._locate_file(folder, info or {})
            if path:
                desc = (info or {}).get('description') or ''
                if desc:
                    try:
                        with open(os.path.splitext(path)[0] + '.desc.txt',
                                  'w', encoding='utf-8') as fh:
                            fh.write(desc[:4000])
                    except OSError:
                        pass
            return title, path

        def _worker(self, pairs, folder, name_base=''):
            files = []
            for idx, (iid, url) in enumerate(pairs, 1):
                if self._stop:
                    self._ui(self._set_row, iid, '已停止', "")
                    continue
                is_douyin = any(k in url.lower() for k in ('douyin.com', 'iesdouyin.com'))
                prev = self._done_map.get(url) or {}
                if prev.get('path') and os.path.isfile(prev['path']):
                    self._ui(self._set_row, iid, '跳过',
                             '之前已下载：' + os.path.basename(prev['path']))
                    continue
                out_base = ''
                if name_base:
                    out_base = name_base if len(pairs) == 1 else '%s_%d' % (name_base, idx)
                    out_base = unique_download_base(folder, out_base)

                def progress(text, _iid=iid):
                    self._ui(self._set_row, _iid, '下载中', text)

                while True:
                    self._ui(self._set_row, iid, '解析中', '获取视频信息…')
                    try:
                        if is_douyin:
                            title, path = douyin_download(
                                url, folder, progress=progress,
                                base_name=out_base or None)
                        else:
                            title, path = self._download_with_ytdlp(
                                iid, url, folder, out_base=out_base)
                        if path:
                            files.append(path)
                        self._fail_counts.pop(url, None)
                        self._save_fails()
                        if path:
                            self._done_map[url] = {
                                'path': path,
                                'time': time.strftime('%Y-%m-%d %H:%M:%S')}
                            self._save_done()
                        self._ui(self._set_done, iid, title,
                                 os.path.basename(path) if path else '已下载')
                        break
                    except Exception as exc:
                        text = str(exc)
                        if self._stop or 'DownloadCancelled' in text:
                            self._ui(self._set_row, iid, '已停止', "")
                            break
                        if text.startswith('抖音图文：'):
                            payload = text[len('抖音图文：'):]
                            head, _, body = payload.partition('\n')
                            self._ui(self._save_article_item, iid, url,
                                     head or '抖音图文', body, ['图文', '待整理'])
                            break
                        if 'Unsupported URL' in text and self._try_article(url, iid):
                            break
                        count = int(self._fail_counts.get(url, 0)) + 1
                        self._fail_counts[url] = count
                        self._save_fails()
                        if count >= 3 or 'Unsupported URL' in text:
                            self._settle(iid, url, text)
                            break
                        wait_total = self._cooldown_seconds()
                        remain = wait_total
                        while remain > 0 and not self._stop:
                            self._ui(self._set_row, iid, '等待重试',
                                     '第 %d 次失败：%d 分 %02d 秒后自动重试（可点停止）'
                                     % (count, remain // 60, remain % 60))
                            time.sleep(5)
                            remain -= 5
                        if self._stop:
                            self._ui(self._set_row, iid, '已停止', "")
                            break
            self._ui(self._finish, files)
        @staticmethod
        def _friendly_error(text):
            if 'Fresh cookies' in text:
                return ('抖音需要 Cookie：把 Cookie 选成 Edge，先在 Edge 打开过 douyin.com，'
                        '再完全退出 Edge 后重试。')
            if 'Could not copy Chrome cookie database' in text:
                return '浏览器还在运行、Cookie 数据库被占用：先完全退出 Edge / Chrome 再试。'
            if 'Failed to decrypt with DPAPI' in text:
                return 'Chrome 新版 Cookie 加密读不了，请改用 Edge 或 Firefox。'
            if 'Unsupported URL' in text:
                return '不是可解析的视频链接（分享文本里只保留链接再试）。'
            if 'Sign in' in text or 'log in' in text.lower():
                return '需要登录：把 Cookie 选成登录过该网站的浏览器再试。'
            return text[:200]

        def _ui(self, fn, *args):
            try:
                self.after(0, lambda: fn(*args))
            except Exception:
                pass

        def _alive(self):
            try:
                return bool(self.winfo_exists())
            except Exception:
                return False

        @staticmethod
        def _mb(value):
            try:
                value = float(value or 0)
            except (TypeError, ValueError):
                value = 0
            if value <= 0:
                return '0 MB'
            if value >= 1024 ** 3:
                return '%.2f GB' % (value / 1024.0 ** 3)
            return '%.1f MB' % (value / 1024.0 ** 2)

        def _set_row(self, iid, state, info):
            if not self._alive():
                return
            row = self._rows.get(iid)
            if not row:
                return
            row['state'] = state
            tag = 'fail' if state == '失败' else ('done' if state == '完成' else "")
            try:
                self.tree.set(iid, 'state', state)
                self.tree.set(iid, 'info', info)
                if tag:
                    self.tree.item(iid, tags=(tag,))
                self.tree.see(iid)
            except Exception:
                pass

        def _set_done(self, iid, title, info):
            if not self._alive():
                return
            row = self._rows.get(iid)
            if row:
                row['state'] = '完成'
            self._set_row(iid, '完成', info)
            try:
                self.tree.set(iid, 'title', title)
            except Exception:
                pass

        def _finish(self, files):
            if not self._alive():
                return
            self._running = False
            self._stop = False
            self.start_button.configure(text='开始下载')
            ok = sum(1 for r in self._rows.values() if r['state'] == '完成')
            bad = sum(1 for r in self._rows.values() if r['state'] == '失败')
            text = '下载结束：完成 %d 条，失败 %d 条。' % (ok, bad)
            if files and not self.auto_var.get():
                text += ' 已保存到：%s（未加入分析队列）' % os.path.dirname(files[0])
            self.footer.set(text)
            try:
                self.app.set_status(text)
                self.app._notify_tray('视频获取', text)
            except Exception:
                pass
            if files and self.auto_var.get():
                try:
                    queue = getattr(self.app, '_video_queue', None)
                    if queue is not None and queue.winfo_exists():
                        queue.deiconify()
                        queue.lift()
                        queue.add_paths(files, auto_start=True)
                    else:
                        VideoQueueDialog(
                            self.app,
                            whisper_model=str(self.app.settings.get('whisper_model') or 'small'),
                            vision_model=str(self.app.settings.get('vision_model')
                                             or 'qwen3-vl:8b-instruct'),
                            with_vision=bool(self.app.settings.get('video_with_vision', True)),
                            split_points=bool(self.app.settings.get('video_split', True)),
                            keep_raw=bool(self.app.settings.get('video_keep_raw', False)),
                            export_subs=bool(self.app.settings.get('video_subs', True)),
                            bilingual=bool(self.app.settings.get('video_bilingual', False)),
                            initial_paths=files, auto_start=True)
                except Exception:
                    pass

        def _close(self):
            if self._running:
                if not messagebox.askyesno(APP_TITLE, '还在下载，停止并关闭？', parent=self):
                    return
                self._stop = True
            self.destroy()

    class BookDistillDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.title('蒸馏一本书')
            self.geometry('760x560')
            self.transient(app.root)
            self.grab_set()
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(5, weight=1)
            self._file = ''
            self._chunks = []
            self._running = False
            self._stop = threading.Event()

            file_row = tk.Frame(self, bg=BG)
            file_row.grid(row=0, column=0, sticky='ew', padx=18, pady=(14, 0))
            file_row.columnconfigure(1, weight=1)
            tk.Label(file_row, text='文件', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=0, sticky='w')
            self.file_var = tk.StringVar()
            tk.Entry(file_row, textvariable=self.file_var, state='readonly', bd=0,
                     highlightbackground=LINE, highlightthickness=1).grid(
                row=0, column=1, sticky='ew', padx=(6, 8), ipady=3)
            ttk.Button(file_row, text='选择文件…',
                       command=self.choose_file).grid(row=0, column=2)

            self.info_var = tk.StringVar(value='支持 PDF / TXT / MD / EPUB')
            tk.Label(self, textvariable=self.info_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=0, sticky='w', padx=18, pady=(6, 0))

            meta = tk.Frame(self, bg=BG)
            meta.grid(row=2, column=0, sticky='ew', padx=18, pady=(8, 0))
            meta.columnconfigure(1, weight=1)
            tk.Label(meta, text='书名', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=0, sticky='w')
            self.title_var = tk.StringVar()
            tk.Entry(meta, textvariable=self.title_var, bd=0,
                     highlightbackground=LINE, highlightthickness=1).grid(
                row=0, column=1, sticky='ew', padx=(6, 12), ipady=3)
            tk.Label(meta, text='分区', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=2, sticky='w')
            self.cat_hint = tk.StringVar(value='自动按书名建分区')
            tk.Label(meta, textvariable=self.cat_hint, bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=3, sticky='w', padx=(6, 0))
            self.title_var.trace_add('write', lambda *a: self._update_cat_hint())

            opt = tk.Frame(self, bg=BG)
            opt.grid(row=3, column=0, sticky='ew', padx=18, pady=(8, 0))
            tk.Label(opt, text='最多处理块数', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left')
            self.limit_var = tk.StringVar(value='0')
            ttk.Spinbox(opt, from_=0, to=9999, textvariable=self.limit_var,
                        width=6).pack(side='left', padx=(6, 4))
            tk.Label(opt, text='0 = 全部；已蒸馏过的块自动跳过', bg=BG,
                     fg='#999999', font=('Microsoft YaHei UI', 9)).pack(side='left')
            tk.Label(opt, text='模型', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left', padx=(16, 0))
            self._engine_options = task_choice_options(
                app.settings, 'book', names=installed_ollama_models(app))
            raw_engine = ''
            assign = app.settings.get('model_assign')
            if isinstance(assign, dict):
                raw_engine = str(assign.get('book') or '').strip()
            if raw_engine and raw_engine not in [v for _t, v in self._engine_options]:
                self._engine_options.append((assignment_label(raw_engine), raw_engine))
            self.engine_var = tk.StringVar(value=assignment_label(raw_engine))
            self.engine_box = ttk.Combobox(
                opt, textvariable=self.engine_var, state='readonly', width=24,
                values=[text for text, _val in self._engine_options])
            self.engine_box.pack(side='left', padx=(6, 0))

            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=4, column=0, sticky='ew', padx=18, pady=(10, 0))
            self.start_btn = ttk.Button(buttons, text='开始蒸馏', command=self.start)
            self.start_btn.pack(side='left')
            self.stop_btn = ttk.Button(buttons, text='停止', command=self.stop,
                                       state='disabled')
            self.stop_btn.pack(side='left', padx=(8, 0))
            ttk.Button(buttons, text='关闭', command=self._close).pack(side='right')
            self.progress_var = tk.StringVar(value='')
            tk.Label(buttons, textvariable=self.progress_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).pack(side='left', padx=(12, 0))

            wrap = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            wrap.grid(row=5, column=0, sticky='nsew', padx=18, pady=(10, 14))
            wrap.rowconfigure(0, weight=1)
            wrap.columnconfigure(0, weight=1)
            self.log_text = tk.Text(wrap, wrap='word', bd=0, highlightthickness=0,
                                     bg=CARD, fg='#333333',
                                     font=('Microsoft YaHei UI', 9), padx=8, pady=6)
            self.log_text.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(wrap, orient='vertical',
                                   command=self.log_text.yview)
            self.log_text.configure(yscrollcommand=scroll.set)
            scroll.grid(row=0, column=1, sticky='ns')
            self.log_text.configure(state='disabled')

        def choose_file(self):
            path = filedialog.askopenfilename(
                parent=self, title='选择书籍文件',
                filetypes=[('书籍文件', '*.pdf *.txt *.md *.epub'),
                           ('所有文件', '*.*')])
            if not path:
                return
            self._file = path
            self.file_var.set(path)
            self.title_var.set(os.path.splitext(os.path.basename(path))[0])
            self._log('读取文件…')
            try:
                title, text = extract_book_text(path)
            except Exception as exc:
                self.info_var.set('读取失败：%s' % str(exc)[:80])
                self._log('读取失败：%s' % str(exc)[:200])
                return
            if len(text.strip()) < 200:
                self._chunks = []
                self.info_var.set('没有提取到可用文字（可能是扫描版 PDF）')
                self._log('没有提取到可用文字：可能是扫描版（图片型）PDF，'
                          '需要 OCR，暂不支持。')
                return
            self._chunks = split_book_chunks(text)
            self.info_var.set('共 %d 块，约 %d 字（每块约 2200 字）'
                              % (len(self._chunks), len(text)))
            if title:
                self.title_var.set(title)
            self._log('已读取《%s》：%d 字，切出 %d 块。'
                      % (title, len(text), len(self._chunks)))

        def _update_cat_hint(self):
            try:
                name = self.title_var.get().strip() or '未命名书籍'
                self.cat_hint.set('自动分区：%s' % name)
            except Exception:
                pass

        def _log(self, message):
            try:
                if not self.winfo_exists():
                    return
                self.log_text.configure(state='normal')
                self.log_text.insert('end', message + '\n')
                self.log_text.see('end')
                self.log_text.configure(state='disabled')
            except Exception:
                pass

        def _log_async(self, message):
            try:
                self.app.root.after(0, lambda m=message: self._log(m))
            except Exception:
                pass

        def _progress(self, index, total, added, note):
            try:
                self.progress_var.set('第 %d/%d 块 · 已入库 %d 条 · %s'
                                      % (index, total, added, note))
            except Exception:
                pass

        def start(self):
            if self._running:
                return
            if not self._file or not self._chunks:
                messagebox.showinfo(APP_TITLE, '先选择一个书籍文件。', parent=self)
                return
            try:
                limit = int(self.limit_var.get() or 0)
            except ValueError:
                limit = 0
            chunks = self._chunks[:limit] if limit > 0 else list(self._chunks)
            if not chunks:
                return
            book = self.title_var.get().strip() or '未命名书籍'
            try:
                category_id = self.app.store.category_by_name(book)['id']
            except Exception:
                category_id = None
            self._update_cat_hint()
            s = self.app.settings
            chosen_engine = ''
            try:
                idx = self.engine_box.current()
                if idx is not None and idx >= 0:
                    chosen_engine = self._engine_options[idx][1]
            except Exception:
                chosen_engine = ''
            assign = dict(s.get('model_assign') or {})
            if chosen_engine:
                assign['book'] = chosen_engine
            else:
                assign.pop('book', None)
            s['model_assign'] = assign
            try:
                save_settings(s)
            except Exception:
                pass
            b_kind, b_model = task_model(s, 'book')
            cfg = None
            local_model = None
            if b_kind == 'local' and b_model:
                local_model = b_model
            elif b_kind == 'api' and b_model:
                cfg = api_config_with_model(ai_config(s), b_model)
            if not local_model and not cfg:
                cfg = ai_config(s)
            categories = [row['name'] for row in self.app.store.categories()]
            key = hashlib.sha1(
                os.path.abspath(self._file).encode('utf-8')).hexdigest()[:12]
            state = load_book_state()
            done = set(state.get(key, {}).get('done') or [])
            total = len(chunks)
            self._stop.clear()
            self._running = True
            self.start_btn.configure(state='disabled')
            self.stop_btn.configure(state='normal')
            self._log('开始蒸馏《%s》：共 %d 块，其中 %d 块之前做过会跳过；'
                      '结果放进分区「%s」。'
                      % (book, total, len(done & set(range(1, total + 1))), book))

            def work():
                added = processed = failed = 0
                for index, (chapter, chunk) in enumerate(chunks, 1):
                    if self._stop.is_set():
                        break
                    if index in done:
                        continue
                    self.app.root.after(
                        0, lambda i=index, t=total, a=added: self._progress(
                            i, t, a, '蒸馏中…'))
                    try:
                        points = extract_book_points(
                            self.app.ollama, cfg, book, chapter, chunk,
                            categories, max_points=6, model=local_model)
                    except Exception as exc:
                        failed += 1
                        self._log_async('第 %d 块失败：%s'
                                        % (index, str(exc)[:80]))
                        continue
                    for point in points:
                        tags = [book, '书籍'] + list(point['tags'][:3])
                        try:
                            _id, created = self.app.store.add_item(
                                point['title'], point['content'], category_id,
                                tags, source='书:%s#%d' % (book, index))
                        except Exception:
                            failed += 1
                            continue
                        if created:
                            added += 1
                    processed += 1
                    done.add(index)
                    state[key] = {'title': book, 'file': self._file,
                                  'done': sorted(done)}
                    save_book_state(state)
                    self._log_async('第 %d 块完成：提取 %d 条，累计入库 %d 条。'
                                    % (index, len(points), added))
                self.app.root.after(0, lambda: self._finished(
                    added, processed, failed, total))

            threading.Thread(target=work, daemon=True).start()

        def stop(self):
            self._stop.set()
            self._log('已请求停止，当前块跑完就停。')

        def _finished(self, added, processed, failed, total):
            self._running = False
            try:
                self.start_btn.configure(state='normal')
                self.stop_btn.configure(state='disabled')
            except Exception:
                pass
            self.progress_var.set('完成')
            self._log('结束：共 %d 块，处理 %d 块，入库 %d 条，失败 %d 块。'
                      % (total, processed, added, failed))
            if added:
                self.app.after_change('书籍蒸馏：新增 %d 条' % added)

        def _close(self):
            self._stop.set()
            self.destroy()

    class ApiDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.title('API 设置')
            self.geometry('720x770')
            self.transient(app.root)
            self.grab_set()
            self.configure(bg=BG)
            self.columnconfigure(1, weight=1)
            settings = app.settings
            self.base_var = tk.StringVar(
                value=str(settings.get('api_base') or ''))
            self.key_var = tk.StringVar(value=str(settings.get('api_key') or ''))
            self.model_var = tk.StringVar(
                value=str(settings.get('api_model') or ''))
            self.whisper_var = tk.StringVar(
                value=str(settings.get('whisper_model') or 'tiny'))

            ttk.Label(self, text='云端模型接口（OpenAI 兼容）：选一个服务商预设，填上自己的 API Key 就能用，不需要本地 Ollama',
                      foreground=MUTED).grid(row=0, column=0, columnspan=2,
                                             sticky='w', padx=18, pady=(16, 10))
            preset_labels = [label for _key, label, _base, _model in API_PROVIDER_PRESETS]
            cur_base = str(settings.get('api_base') or '').strip().rstrip('/')
            cur_model = str(settings.get('api_model') or '').strip()
            cur_label = ('DeepSeek' if (not cur_base and not cur_model)
                         else '自定义（自己填地址和模型名）')
            if cur_base or cur_model:
                for _key, _label, _base, _model in API_PROVIDER_PRESETS:
                    if _base and _base.rstrip('/') == cur_base and _model == cur_model:
                        cur_label = _label
                        break
            if not self.base_var.get():
                matched = [x for x in API_PROVIDER_PRESETS if x[1] == cur_label]
                if matched and matched[0][2]:
                    self.base_var.set(matched[0][2])
                    if not self.model_var.get():
                        self.model_var.set(matched[0][3])
            self.provider_var = tk.StringVar(value=cur_label)
            tk.Label(self, text='服务商预设', bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=0, sticky='w', padx=(18, 10), pady=6)
            self.provider_box = ttk.Combobox(
                self, textvariable=self.provider_var, values=preset_labels,
                state='readonly', width=28)
            self.provider_box.grid(row=1, column=1, sticky='w', padx=(0, 18), pady=6)
            self.provider_box.bind('<<ComboboxSelected>>', self._apply_preset)
            self._row(2, '接口地址', self.base_var)
            self._row(3, 'API Key', self.key_var, show='*')
            self._row(4, '模型名', self.model_var)
            tk.Label(self, text='语音模型（可选）', bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=5, column=0, sticky='w', padx=(18, 10), pady=6)
            self.whisper_box = ttk.Combobox(self, textvariable=self.whisper_var,
                                            values=('tiny', 'base', 'small', 'medium',
                                                    'large-v3', 'large-v3-turbo'),
                                            state='readonly', width=18)
            self.whisper_box.grid(row=5, column=1, sticky='w', padx=(0, 18), pady=6)
            tk.Label(self, text='画面模型（可选）', bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=6, column=0, sticky='w', padx=(18, 10), pady=6)
            self.vision_var = tk.StringVar(
                value=str(settings.get('vision_model') or 'qwen3-vl:8b-instruct'))
            self.vision_box = ttk.Combobox(
                self, textvariable=self.vision_var,
                values=('qwen3-vl:8b-instruct', 'qwen3-vl:4b-instruct',
                        'qwen3-vl:32b', 'qwen3-vl:fixed'),
                state='readonly', width=22)
            self.vision_box.grid(row=6, column=1, sticky='w', padx=(0, 18), pady=6)
            self.api_vision_var = tk.StringVar(
                value=str(settings.get('api_vision_model') or ''))
            self._row(7, '画面API模型（可选）', self.api_vision_var)
            tk.Label(self, text='联网搜索（可选）', bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=8, column=0, sticky='w', padx=(18, 10), pady=6)
            self.search_provider_var = tk.StringVar()
            provider_labels = [label for _key, label in SEARCH_PROVIDER_CHOICES]
            saved_provider = str(settings.get('search_provider') or 'free').strip().lower()
            if saved_provider == 'bing':
                saved_provider = 'free'
            saved_label = next((lab for key, lab in SEARCH_PROVIDER_CHOICES
                                if key == saved_provider), provider_labels[0])
            self.search_provider_var.set(saved_label)
            self.search_box = ttk.Combobox(self, textvariable=self.search_provider_var,
                                           values=provider_labels, state='readonly',
                                           width=26)
            self.search_box.grid(row=8, column=1, sticky='w', padx=(0, 18), pady=6)
            self.search_key_var = tk.StringVar(
                value=str(settings.get('search_api_key') or ''))
            self._row(9, '搜索 Key（可选）', self.search_key_var, show='*')
            tk.Label(self, text='没有本地 Ollama 也能用：在「服务商预设」里选一个（DeepSeek / OpenAI / 硅基流动 / 通义 / Kimi / 智谱 / OpenRouter），'
                                '填上你自己的 API Key 保存即可，之后问答默认走云端模型。'
                                '本地 Ollama 只是可选项；语音/画面模型、联网搜索（默认内置免费搜索 360/百度，也可选 Tavily / 博查）按需配置。'
                                'Key 只保存在本机 设置.json。',
                     bg=BG, fg='#999999', font=('Microsoft YaHei UI', 9),
                     wraplength=640, justify='left').grid(
                row=10, column=0, columnspan=2, sticky='w', padx=18, pady=(8, 0))
            self.status_var = tk.StringVar(value='')
            tk.Label(self, textvariable=self.status_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=11, column=0, columnspan=2, sticky='w', padx=18, pady=(6, 0))
            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=12, column=0, columnspan=2, sticky='ew',
                         padx=18, pady=(10, 16))
            ttk.Button(buttons, text='测试连接', command=self.test).pack(side='left')
            ttk.Button(buttons, text='保存', command=self.save).pack(side='right')
            ttk.Button(buttons, text='取消', command=self.destroy).pack(
                side='right', padx=(0, 8))
            self.bind('<Escape>', lambda _e: self.destroy())

        def _apply_preset(self, _event=None):
            label = self.provider_var.get().strip()
            for _key, _label, base, model in API_PROVIDER_PRESETS:
                if _label == label and base:
                    self.base_var.set(base)
                    self.model_var.set(model)
                    return

        def _row(self, row, label, var, show=None):
            tk.Label(self, text=label, bg=BG, fg='#333333',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=row, column=0, sticky='w', padx=(18, 10), pady=6)
            entry = tk.Entry(self, textvariable=var, bd=0, highlightbackground=LINE,
                             highlightthickness=1, font=('Microsoft YaHei UI', 10),
                             show=show)
            entry.grid(row=row, column=1, sticky='ew', padx=(0, 18), ipady=6, pady=6)
            return entry

        def _config(self):
            return {'key': self.key_var.get().strip(),
                    'base': self.base_var.get().strip().rstrip('/'),
                    'model': self.model_var.get().strip()}

        def test(self):
            config = self._config()
            if not config['key'] or not config['base']:
                self.status_var.set('先填接口地址和 Key。')
                return
            self.status_var.set('测试中…')

            def work():
                try:
                    ok, text = ai_check(config)
                except Exception as exc:
                    ok, text = False, str(exc)
                self.app.root.after(0, lambda: self.status_var.set(
                    ('连接正常：' if ok else '连接失败：') + text))
            threading.Thread(target=work, daemon=True).start()

        def save(self):
            config = self._config()
            self.app.settings['api_base'] = config['base']
            self.app.settings['api_key'] = config['key']
            self.app.settings['api_model'] = config['model']
            self.app.settings['whisper_model'] = self.whisper_var.get().strip() or 'tiny'
            self.app.settings['vision_model'] = self.vision_var.get().strip() or 'qwen3-vl:8b-instruct'
            self.app.settings['api_vision_model'] = self.api_vision_var.get().strip()
            label_to_provider = {lab: key for key, lab in SEARCH_PROVIDER_CHOICES}
            self.app.settings['search_provider'] = label_to_provider.get(
                self.search_provider_var.get().strip(), 'free')
            self.app.settings['search_api_key'] = self.search_key_var.get().strip()
            save_settings(self.app.settings)
            self.app.set_status('API 配置已保存。')
            try:
                ask = getattr(self.app, 'ask', None)
                if ask is not None and config['key'] and config['base']:
                    ask.online_var.set(True)
                    ask.model_var.set('API · %s（云端）' % (config['model'] or 'API'))
                    ask.refresh_models()
            except Exception:
                pass
            self.destroy()

    class ModelAssignDialog(tk.Toplevel):
        """模型分配：每个模型调用点单独选本地模型 / 云端 API 模型。"""

        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.title('模型分配')
            self.geometry('720x560')
            self.transient(app.root)
            self.configure(bg=BG)
            try:
                app.settings.update(load_settings())
            except Exception:
                pass
            settings = app.settings
            names = installed_ollama_models(app)
            self.columnconfigure(1, weight=1)

            tk.Label(self, text='每个功能都可以单独选择用哪个模型；选「跟随默认」则沿用原来的设置。',
                     bg=BG, fg=MUTED, font=('Microsoft YaHei UI', 9)).grid(
                row=0, column=0, columnspan=2, sticky='w', padx=18, pady=(14, 4))
            tk.Label(self, text='「本地 · xxx」走本机 Ollama；「云端 API · xxx」走「API 设置」里的接口和 Key。'
                                '语义向量模型切换后要重新生成全部向量，会慢一些。',
                     bg=BG, fg='#999999', font=('Microsoft YaHei UI', 9),
                     wraplength=660, justify='left').grid(
                row=1, column=0, columnspan=2, sticky='w', padx=18, pady=(0, 8))
            row = 2
            self._rows = {}
            for key, label, _kind in MODEL_TASKS:
                tk.Label(self, text=label, bg=BG, fg='#333333',
                         font=('Microsoft YaHei UI', 9)).grid(
                    row=row, column=0, sticky='w', padx=(18, 10), pady=4)
                options = task_choice_options(settings, key, names=names)
                raw = ''
                assign = settings.get('model_assign')
                if isinstance(assign, dict):
                    raw = str(assign.get(key) or '').strip()
                if raw and raw not in [val for _text, val in options]:
                    options.append((assignment_label(raw), raw))
                var = tk.StringVar(value=assignment_label(raw))
                box = ttk.Combobox(self, textvariable=var, state='readonly',
                                   width=30, values=[text for text, _val in options])
                box.grid(row=row, column=1, sticky='w', padx=(0, 18), pady=4)
                self._rows[key] = (var, options)
                row += 1

            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=row, column=0, columnspan=2, sticky='ew',
                         padx=18, pady=(12, 16))
            ttk.Button(buttons, text='保存', command=self.save).pack(side='right')
            ttk.Button(buttons, text='取消', command=self.destroy).pack(
                side='right', padx=(0, 8))
            ttk.Button(buttons, text='全部跟随默认',
                       command=self.reset).pack(side='left')
            self.bind('<Escape>', lambda _e: self.destroy())

        def reset(self):
            for key, (var, options) in self._rows.items():
                default_label = next((text for text, val in options if val == ''),
                                     '跟随默认')
                var.set(default_label)

        def save(self):
            settings = self.app.settings
            assign = {}
            for key, (var, options) in self._rows.items():
                label = var.get()
                value = ''
                for text, val in options:
                    if text == label:
                        value = val
                        break
                if value:
                    assign[key] = value
            settings['model_assign'] = assign
            e_kind, e_model = task_model(settings, 'embed')
            old_embed = ''
            try:
                old_embed = str(self.app.ollama.embed_model or '')
            except Exception:
                pass
            new_embed = e_model if (e_kind == 'local' and e_model) else str(
                settings.get('embed_model') or 'bge-m3:latest')
            settings['embed_model'] = new_embed
            try:
                self.app.ollama.embed_model = new_embed
                self.app.semantic.model = new_embed
                self.app.semantic.mark_dirty()
            except Exception:
                pass
            save_settings(settings)
            changed = bool(old_embed) and new_embed != old_embed
            self.app.set_status('模型分配已保存。' + (
                '语义向量模型已切换为 %s，首次检索会重新生成全部向量（较慢）。' % new_embed
                if changed else ''))
            if changed:
                try:
                    self.app.semantic.build_async()
                except Exception:
                    pass
            self.destroy()

    class WarehousePage(ttk.Frame):
        def __init__(self, parent, app):
            super().__init__(parent)
            self.app = app
            self._build()
            self.refresh_categories()
            self._refresh_views()

        def _build(self):
            self.columnconfigure(0, weight=1)
            self.rowconfigure(1, weight=1)

            self.top_links = tk.Frame(self, bg=BG)
            self.top_links.place(relx=1.0, x=-26, y=14, anchor='ne')
            link_font = (UI_FONT, 9)

            self.diary_btn = RoundedButton(
                self.top_links, '日记 0', kind='ghost', height=30, padx=10,
                font=link_font, command=lambda: self.app.show_library(
                    lambda: self.app.store.list_items(tag=DIARY_TAG), '日记'))
            self.diary_btn.pack(side='right')
            self.inbox_btn = RoundedButton(
                self.top_links, '收件箱 0', kind='ghost', height=30, padx=10,
                font=link_font, command=lambda: self.app.show_library(
                    lambda: self.app.store.list_items(inbox=True), '收件箱'))
            self.inbox_btn.pack(side='right', padx=(0, 4))
            self.remind_btn = RoundedButton(
                self.top_links, '提醒 0', kind='ghost', height=30, padx=10,
                font=link_font, command=self.show_reminders)
            self.remind_btn.pack(side='right', padx=(0, 4))
            self.conflict_btn = RoundedButton(
                self.top_links, '查矛盾', kind='ghost', height=30, padx=10,
                font=link_font, command=lambda: ConflictDialog(self.app))
            self.conflict_btn.pack(side='right', padx=(0, 4))
            self.gap_btn = RoundedButton(
                self.top_links, '知识缺口 0', kind='ghost', height=30, padx=10,
                font=link_font, command=lambda: KnowledgeGapDialog(self.app))
            self.gap_btn.pack(side='right', padx=(0, 4))

            search_wrap = tk.Frame(self, bg=BG)
            search_wrap.grid(row=0, column=0, sticky='ew', padx=70, pady=(68, 0))
            search_wrap.columnconfigure(0, weight=1)
            self.search_var = tk.StringVar()
            self.search_entry = RoundedEntry(
                search_wrap, textvariable=self.search_var, width_chars=46,
                font=(UI_FONT, 14), height=44, radius=12)
            self.search_entry.grid(row=0, column=0, sticky='ew', padx=(0, 10))
            self.search_entry.bind_entry('<Return>', self.search)
            RoundedButton(search_wrap, '搜索', command=self.search,
                          kind='primary', height=44, padx=22,
                          font=(UI_FONT, 11, 'bold'), radius=12).grid(
                row=0, column=1, sticky='ns')

            filters = tk.Frame(search_wrap, bg=BG)
            filters.grid(row=1, column=0, columnspan=2, sticky='w', pady=(10, 0))
            small = (UI_FONT, 9)

            def lbl(text, pad=(0, 0)):
                tk.Label(filters, text=text, bg=BG, fg=MUTED,
                         font=small).pack(side='left', padx=pad)

            lbl('条件')
            self.f_type = tk.StringVar(value='全部')
            self.f_type_box = RoundedSelect(
                filters, self.f_type,
                values=('全部', '日记', '待办', '视频', '图片', '书籍',
                        '方法', '事实', '偏好', '教训', '故事', '观点'),
                width_chars=3, height=30, font=small)
            self.f_type_box.pack(side='left', padx=(5, 6))
            lbl('分类')
            self.f_cat = tk.StringVar(value='全部')
            self.f_cat_box = RoundedSelect(
                filters, self.f_cat, values=('全部', '收件箱'),
                width_chars=4, height=30, font=small)
            self.f_cat_box.pack(side='left', padx=(5, 6))
            lbl('导入时间')
            self.f_time = tk.StringVar(value='全部')
            self.f_time_box = RoundedSelect(
                filters, self.f_time,
                values=('全部', '今天', '近7天', '近30天', '近90天', '今年', '自定义'),
                width_chars=4, height=30, font=small)
            self.f_time_box.pack(side='left', padx=(5, 5))
            self.f_from = tk.StringVar()
            self.f_to = tk.StringVar()
            e_from = RoundedEntry(filters, textvariable=self.f_from, width_chars=7,
                                  font=small, height=30)
            e_from.pack(side='left')
            tk.Label(filters, text='至', bg=BG, fg=MUTED, font=small).pack(
                side='left', padx=(4, 4))
            e_to = RoundedEntry(filters, textvariable=self.f_to, width_chars=7,
                                font=small, height=30)
            e_to.pack(side='left')
            for widget in (e_from, e_to):
                widget.bind_entry('<Return>', self.search)
            lbl('标签', pad=(7, 0))
            self.f_tag = tk.StringVar()
            e_tag = RoundedEntry(filters, textvariable=self.f_tag, width_chars=5,
                                 font=small, height=30)
            e_tag.pack(side='left', padx=(5, 6))
            e_tag.bind_entry('<Return>', self.search)
            RoundedButton(filters, '重置', command=self._reset_filters,
                          kind='ghost', height=30, padx=7, font=small).pack(side='left')
            RoundedButton(filters, '别名表', command=self._edit_aliases,
                          kind='ghost', height=30, padx=7, font=small).pack(
                side='left', padx=(1, 0))
            lbl('视图', pad=(7, 0))
            self.view_var = tk.StringVar()
            self.view_box = RoundedSelect(filters, self.view_var, values=(),
                                          width_chars=4, height=30, font=small)
            self.view_box.pack(side='left', padx=(5, 0))
            self.view_box.bind('<<ComboboxSelected>>', self._apply_view)
            RoundedButton(filters, '保存', command=self._save_view,
                          kind='ghost', height=30, padx=7, font=small).pack(
                side='left', padx=(3, 0))
            RoundedButton(filters, '删除', command=self._delete_view,
                          kind='ghost', height=30, padx=7, font=small).pack(
                side='left', padx=(1, 0))

            source_row = tk.Frame(search_wrap, bg=BG)
            source_row.grid(row=2, column=0, columnspan=2, sticky='w', pady=(8, 0))
            tk.Label(source_row, text='来源', bg=BG, fg=MUTED,
                     font=small).pack(side='left')
            self.f_source = tk.StringVar()
            self.source_box = RoundedComboEntry(source_row, self.f_source, values=(),
                                                width_chars=26, font=small, height=30)
            self.source_box.pack(side='left', padx=(6, 10))
            self.source_box.bind('<Return>', self.search)
            self.source_box.bind('<<ComboboxSelected>>', self.search)
            tk.Label(source_row,
                     text='可选：点下拉选常用来源，或直接输入关键词（如 抖音 / 书: / 随手记 / [KB]；多个词用空格隔开表示同时包含）',
                     bg=BG, fg=SUBTLE, font=small).pack(side='left')

            actions = tk.Frame(self, bg=BG)
            actions.grid(row=1, column=0)
            RoundedButton(actions, '导 入', command=self.import_menu, kind='primary',
                          height=66, padx=42, radius=14,
                          font=(UI_FONT, 15)).pack(side='left', padx=22, pady=10)
            RoundedButton(actions, '导 出', command=self.export_markdown,
                          kind='secondary', height=66, padx=42, radius=14,
                          font=(UI_FONT, 15)).pack(side='left', padx=22, pady=10)

            self.cat_frame = tk.Frame(self, bg=BG)
            self.cat_frame.grid(row=2, column=0, sticky='ew', padx=40, pady=(12, 18))
            make_page_tab(self, True, lambda: self.app.show_page('ask'))

        def refresh_categories(self):
            stats = self.app.store.stats()
            try:
                self.inbox_btn.configure(text='收件箱 %d' % stats['inbox'])
                diary_count = len(self.app.store.list_items(tag=DIARY_TAG))
                self.diary_btn.configure(text='日记 %d' % diary_count)
                own_count = len(due_reminders(self.app.store))
                self.remind_btn.configure(text='提醒 %d' % own_count)
                self.gap_btn.configure(text='知识缺口 %d' % len(load_gaps()))
            except Exception:
                pass
            for widget in self.cat_frame.winfo_children():
                widget.destroy()
            categories = self.app.store.categories()
            try:
                names = ['全部', '收件箱'] + [row['name'] for row in categories]
                self.f_cat_box.configure(values=names)
                if self.f_cat.get() not in names:
                    self.f_cat.set('全部')
            except Exception:
                pass
            try:
                if hasattr(self, 'source_box'):
                    self.source_box.configure(values=source_filter_hints(self.app.store))
            except Exception:
                pass
            per_row = 7
            for index, row in enumerate(categories):
                tab = IndexTab(
                    self.cat_frame, row['name'], row['item_count'],
                    lambda cid=row['id'], lb=row['name']:
                        self.app.open_category(cid, False, lb),
                    width=150, height=54)
                tab.grid(row=index // per_row, column=index % per_row,
                         padx=4, pady=3, sticky='s')
            for column in range(max(1, min(per_row, len(categories) or 1))):
                self.cat_frame.columnconfigure(column, weight=1)

        def _draw_cat_tab(self, canvas, name, count):
            canvas.delete('all')
            w, h, r = 150, 52, 12
            canvas.create_polygon(
                0, h, 0, r, r, 0, w - r, 0, w, r, w, h,
                smooth=True, splinesteps=24, fill='#ffffff', outline='#d6d6d6')
            canvas.create_text(w / 2, h / 2 - 6, text=name, fill='#333333',
                               font=('Microsoft YaHei UI', 11), width=w - 24)
            canvas.create_text(w / 2, h - 13, text=str(count), fill='#999999',
                               font=('Microsoft YaHei UI', 8))

        def show_reminders(self):
            ReminderDialog(self.app, show_all=True)

        def _collect_filters(self):
            today = datetime.date.today()
            kind = self.f_type.get() or '全部'
            cat = self.f_cat.get() or '全部'
            time_sel = self.f_time.get() or '全部'
            start = end = ''
            if time_sel == '今天':
                start = end = today.strftime('%Y-%m-%d')
            elif time_sel == '近7天':
                start = (today - datetime.timedelta(days=6)).strftime('%Y-%m-%d')
            elif time_sel == '近30天':
                start = (today - datetime.timedelta(days=29)).strftime('%Y-%m-%d')
            elif time_sel == '近90天':
                start = (today - datetime.timedelta(days=89)).strftime('%Y-%m-%d')
            elif time_sel == '今年':
                start = '%d-01-01' % today.year
            elif time_sel == '自定义':
                try:
                    start = validate_date(self.f_from.get())
                    end = validate_date(self.f_to.get())
                except ValueError:
                    raise ValueError('自定义日期格式应为 YYYY-MM-DD。')
            return {'type': kind, 'category': cat, 'start': start, 'end': end,
                    'tag': self.f_tag.get().strip(),
                    'source': self.f_source.get().strip()}

        def _reset_filters(self):
            self.f_type.set('全部')
            self.f_cat.set('全部')
            self.f_time.set('全部')
            self.f_from.set('')
            self.f_to.set('')
            self.f_tag.set('')
            self.f_source.set('')

        def _refresh_views(self):
            try:
                names = list(load_views().keys())
            except Exception:
                names = []
            try:
                self.view_box.configure(values=[''] + names)
                if self.view_var.get() not in names:
                    self.view_var.set('')
            except Exception:
                pass

        def _save_view(self):
            from tkinter import simpledialog
            name = simpledialog.askstring('保存视图', '给当前搜索与条件起个名字：',
                                          parent=self)
            if not name or not name.strip():
                return
            name = name.strip()[:30]
            views = load_views()
            views[name] = {
                'query': self.search_var.get().strip(),
                'type': self.f_type.get(), 'category': self.f_cat.get(),
                'time': self.f_time.get(), 'from': self.f_from.get(),
                'to': self.f_to.get(), 'tag': self.f_tag.get(),
                'source': self.f_source.get(),
            }
            save_views(views)
            self._refresh_views()
            self.view_var.set(name)
            self.app.set_status('已保存视图：%s' % name)

        def _delete_view(self):
            name = self.view_var.get().strip()
            if not name:
                return
            views = load_views()
            if name in views:
                views.pop(name, None)
                save_views(views)
                self.app.set_status('已删除视图：%s' % name)
            self._refresh_views()

        def _apply_view(self, _event=None):
            name = self.view_var.get().strip()
            if not name:
                return
            view = load_views().get(name)
            if not view:
                return
            self.search_var.set(view.get('query') or '')
            self.f_type.set(view.get('type') or '全部')
            self.f_cat.set(view.get('category') or '全部')
            self.f_time.set(view.get('time') or '全部')
            self.f_from.set(view.get('from') or '')
            self.f_to.set(view.get('to') or '')
            self.f_tag.set(view.get('tag') or '')
            self.f_source.set(view.get('source') or '')
            self.search()

        def _edit_aliases(self):
            win = tk.Toplevel(self)
            win.title('别名 / 同义词表')
            win.geometry('560x420')
            win.transient(self.app.root)
            win.configure(bg=BG)
            tk.Label(win, text='每行一组：主词 = 别名1, 别名2（搜到同组任意一个词，整组词一起参与检索）',
                     bg=BG, fg=MUTED, font=('Microsoft YaHei UI', 9)).pack(
                anchor='w', padx=14, pady=(12, 6))
            box = tk.Frame(win, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            box.pack(fill='both', expand=True, padx=14)
            text = tk.Text(box, wrap='word', bd=0, highlightthickness=0, bg=CARD,
                           fg='#222222', font=('Microsoft YaHei UI', 10),
                           padx=8, pady=6)
            text.pack(fill='both', expand=True)
            aliases = load_alias_map()
            lines = ['%s = %s' % (key, ', '.join(vals))
                     for key, vals in aliases.items()]
            text.insert('1.0', '\n'.join(lines))

            def save():
                data = {}
                for line in text.get('1.0', 'end-1c').splitlines():
                    line = line.replace('＝', '=').strip()
                    if '=' not in line:
                        continue
                    key, _, rest = line.partition('=')
                    key = key.strip()
                    if not key:
                        continue
                    vals = [x.strip() for x in re.split(r'[,，、;；]', rest) if x.strip()]
                    data[key] = vals
                save_alias_map(data)
                win.destroy()
                self.app.set_status('别名表已保存：%d 组' % len(data))

            btns = tk.Frame(win, bg=BG)
            btns.pack(fill='x', padx=14, pady=10)
            ttk.Button(btns, text='保存', command=save).pack(side='right')
            ttk.Button(btns, text='取消', command=win.destroy).pack(
                side='right', padx=(0, 8))

        def _run_search(self, text, flt):
            index = self.app.index
            store = self.app.store
            if text:
                expanded = expand_query_with_aliases(text)
                rows = index.search(expanded, top_k=5000)
                ids = {r['id'] for r in rows}
                extra = substring_search(store, text, limit=300, exclude_ids=ids)
                if extra:
                    rows = rows + extra
            else:
                rows = [dict(row) for row in store.list_items(archived=False)]
            try:
                attach_provenance(store, rows)
            except Exception:
                pass
            return filter_search_rows(rows, flt)[:200]

        def search(self, _event=None):
            raw = self.search_var.get().strip()
            try:
                flt = self._collect_filters()
                parsed = parse_search_query(raw)
                flt = merge_search_filters(flt, parsed)
            except ValueError as exc:
                messagebox.showinfo(APP_TITLE, str(exc))
                return
            has_filter = (
                flt.get('type', '全部') != '全部'
                or flt.get('category', '全部') != '全部'
                or bool(flt.get('start')) or bool(flt.get('end'))
                or bool(flt.get('tag')) or bool(flt.get('source'))
                or bool(flt.get('exclude')) or bool(flt.get('title')))
            if not raw and not has_filter:
                return
            text = parsed['text']
            try:
                def loader(t=text, f=flt):
                    return self._run_search(t, f)
                loader()
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '搜索失败：%s' % exc)
                return
            parts = [('搜索：%s' % raw) if raw else '筛选']
            if flt['type'] != '全部':
                parts.append('类型=%s' % flt['type'])
            if flt['category'] != '全部':
                parts.append('分类=%s' % flt['category'])
            if flt['start'] or flt['end']:
                parts.append('导入 %s~%s' % (flt['start'] or '…', flt['end'] or '…'))
            if flt['tag']:
                parts.append('标签含「%s」' % flt['tag'])
            if flt.get('source'):
                parts.append('来源含「%s」' % flt['source'])
            if flt.get('exclude'):
                parts.append('排除 %s' % ' '.join(flt['exclude']))
            if flt.get('title'):
                parts.append('标题含「%s」' % flt['title'])
            self.app.show_library(loader, ' · '.join(parts))

        def import_menu(self):
            menu = tk.Menu(self, tearoff=0)
            menu.add_command(label='导入文本文件（md/txt）…',
                             command=lambda: self.import_paths(False))
            menu.add_command(label='导入文本文件夹（md/txt）…',
                             command=lambda: self.import_paths(True))
            menu.add_command(label='蒸馏一本书（PDF/TXT/EPUB）…',
                             command=lambda: BookDistillDialog(self.app))
            menu.add_command(label='从链接下载视频…', command=self.video_fetch)
            menu.add_command(label='分析视频文件夹（视频 → 知识点）…',
                             command=self.analyze_video_folder)
            menu.add_command(label='同步抖音收藏…', command=lambda: DouyinFavDialog(self.app))
            menu.add_command(label='导入视频（转录 + 画面分析）…', command=self.video_dialog)
            menu.add_separator()
            menu.add_command(label='手动新建一条…', command=lambda: self.app.open_editor(None))
            menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())

        def import_paths(self, folder):
            paths = []
            if folder:
                chosen = filedialog.askdirectory(parent=self.app.root,
                                                 title='选择要导入的文本文件夹')
                if not chosen:
                    return
                video_paths = []
                try:
                    for root_dir, _dirs, names in os.walk(chosen):
                        for name in names:
                            if name.lower().endswith(VideoQueueDialog.VIDEO_EXTS):
                                video_paths.append(os.path.join(root_dir, name))
                except OSError:
                    video_paths = []
                if video_paths and messagebox.askyesno(
                        APP_TITLE,
                        '这个文件夹里有 %d 个视频。\n'
                        '要按「分析视频文件夹」把这些视频加入分析队列吗？\n\n'
                        '选「否」= 当普通文本文件夹导入（只收 md/txt）。' % len(video_paths),
                        parent=self.app.root):
                    self._analyze_video_paths(video_paths)
                    return
                paths = [chosen]
            else:
                picked = filedialog.askopenfilenames(
                    parent=self.app.root, title='选择文本文件',
                    filetypes=[('文本文件', '*.md *.markdown *.txt *.log *.text'),
                               ('所有文件', '*.*')])
                paths = list(picked)
            if not paths:
                return
            self.app.set_status('导入中…')

            def work():
                files = added = skipped = 0
                errors = []
                for path in paths:
                    try:
                        result = import_path(self.app.store, path)
                        files += result['files']
                        added += result['added']
                        skipped += result['skipped']
                    except Exception as exc:
                        errors.append('%s：%s' % (os.path.basename(path), exc))

                def done():
                    self.app.after_change()
                    text = '导入完成：%d 个文件，新增 %d 条，跳过重复 %d 条。' % (
                        files, added, skipped)
                    self.app.set_status(text)
                    if errors:
                        messagebox.showwarning(APP_TITLE, text + '\n\n' + '\n'.join(errors[:5]))
                self.app.root.after(0, done)
            threading.Thread(target=work, daemon=True).start()

        def video_fetch(self):
            VideoFetchDialog(self.app)

        def analyze_video_folder(self):
            folder = filedialog.askdirectory(
                parent=self.app.root,
                title='选择装着视频的文件夹（会自动扫描里面的视频）')
            if not folder:
                return
            paths = []
            for root_dir, _dirs, files in os.walk(folder):
                for name in sorted(files):
                    if name.lower().endswith(VideoQueueDialog.VIDEO_EXTS):
                        paths.append(os.path.join(root_dir, name))
            if not paths:
                messagebox.showinfo(APP_TITLE,
                                    '这个文件夹里没找到视频文件。\n'
                                    '（选文件夹窗口只显示文件夹、不显示文件，'
                                    '选「下载」后直接点确认即可）')
                return
            self._analyze_video_paths(paths)

        def _analyze_video_paths(self, paths):
            queue = getattr(self.app, '_video_queue', None)
            if queue is not None and queue.winfo_exists():
                queue.deiconify()
                queue.lift()
                queue.add_paths(paths)
            else:
                s = self.app.settings
                VideoQueueDialog(
                    self.app,
                    whisper_model=str(s.get('whisper_model') or 'small'),
                    vision_model=str(s.get('vision_model')
                                     or 'qwen3-vl:8b-instruct'),
                    with_vision=bool(s.get('video_with_vision', True)),
                    split_points=bool(s.get('video_split', True)),
                    keep_raw=bool(s.get('video_keep_raw', False)),
                    export_subs=bool(s.get('video_subs', True)),
                    bilingual=bool(s.get('video_bilingual', False)),
                    initial_paths=paths)

        def video_dialog(self):
            VideoDialog(self.app)

        def import_videos(self, whisper_model=None, vision_model=None, with_vision=True,
                          split_points=True, keep_raw=False):
            picked = filedialog.askopenfilenames(
                parent=self.app.root, title='选择视频文件',
                filetypes=[('视频文件', '*.mp4 *.mkv *.mov *.avi *.webm *.flv '
                                        '*.m4v *.ts *.wmv *.mpg *.mpeg'),
                           ('所有文件', '*.*')])
            paths = list(picked)
            if not paths:
                return
            self.app.set_status('视频分析：准备中…（首次会下载语音模型）')

            def work():
                done = []
                errors = []
                for index, path in enumerate(paths, 1):
                    name = os.path.basename(path)

                    def progress(text, i=index, n=len(paths), nm=name):
                        self.app.root.after(0, lambda: self.app.set_status(
                            '视频 %d/%d · %s · %s' % (i, n, nm, text)))

                    try:
                        result = analyze_video(self.app.store, self.app.ollama, path,
                                               with_vision=with_vision, progress=progress,
                                               whisper_model=whisper_model,
                                               vision_model=vision_model,
                                               split_points=split_points,
                                               keep_raw=keep_raw)
                        done.append(result)
                    except Exception as exc:
                        errors.append('%s：%s' % (name, exc))

                def finish():
                    self.app.after_change()
                    total = sum(len(r.get('points') or []) + (1 if r.get('item_id') else 0)
                                for r in done)
                    text = '视频分析完成：新增 %d 条。' % total
                    self.app.set_status(text)
                    if errors:
                        messagebox.showwarning(APP_TITLE, text + '\n\n' +
                                               '\n'.join(errors[:5]))
                self.app.root.after(0, finish)
            threading.Thread(target=work, daemon=True).start()

        def export_markdown(self):
            folder = filedialog.askdirectory(parent=self.app.root, title='导出到哪个文件夹')
            if not folder:
                return
            try:
                count = self.app.store.export_markdown(folder)
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '导出失败：%s' % exc)
                return
            messagebox.showinfo(APP_TITLE, '已导出 %d 条到：\n%s' % (count, folder))
    class LibraryPage(ttk.Frame):
        def __init__(self, parent, app):
            super().__init__(parent)
            self.app = app
            self._loader = None
            self._rows = []
            self.base_title = '全部条目'
            self._build()

        def _build(self):
            self.columnconfigure(0, weight=1)
            self.rowconfigure(1, weight=1)

            head = tk.Frame(self, bg=BG)
            head.grid(row=0, column=0, sticky='ew', padx=20, pady=(16, 10))
            RoundedButton(head, '← 仓库',
                          command=lambda: self.app.show_page('warehouse'),
                          kind='ghost', height=32, padx=10,
                          font=(UI_FONT, 10)).pack(side='left')
            self.title_var = tk.StringVar(value='全部条目')
            tk.Label(head, textvariable=self.title_var, bg=BG, fg=INK,
                     font=(UI_FONT, 15, 'bold')).pack(side='left', padx=(14, 0))
            RoundedButton(head, '＋ 新建',
                          command=lambda: self.app.open_editor(None),
                          kind='primary', height=34, padx=14,
                          font=(UI_FONT, 10)).pack(side='right')

            content = tk.Frame(self, bg=BG)
            content.grid(row=1, column=0, sticky='nsew', padx=20, pady=(0, 18))
            content.rowconfigure(0, weight=1)
            content.columnconfigure(0, weight=1)

            list_panel = RoundedPanel(content, padx=1, pady=1, radius=12, height=260)
            list_panel.grid(row=0, column=0, sticky='nsew')
            holder = list_panel.body
            self.tree = ttk.Treeview(holder,
                                     columns=('title', 'cat', 'tags', 'source', 'updated'),
                                     show='headings', selectmode='browse')
            for column, text, width, anchor, stretch in (
                    ('title', '标题', 280, 'w', True), ('cat', '分类', 82, 'w', False),
                    ('tags', '标签', 170, 'w', False), ('source', '来源标签', 390, 'w', True),
                    ('updated', '更新时间', 140, 'w', False)):
                self.tree.heading(column, text=text, anchor=anchor)
                self.tree.column(column, width=width, minwidth=60, anchor=anchor,
                                 stretch=stretch)
            self.tree.tag_configure('hover', background='#fafafa')
            self.tree.pack(side='left', fill='both', expand=True)
            scroll = ttk.Scrollbar(holder, orient='vertical', command=self.tree.yview)
            self.tree.configure(yscrollcommand=scroll.set)
            scroll.pack(side='right', fill='y')
            self._hover_row = None
            self.tree.bind('<Double-1>', self._open_selected)
            self.tree.bind('<Return>', self._open_selected)
            self.tree.bind('<<TreeviewSelect>>', self._on_select)
            self.tree.bind('<Motion>', self._on_tree_motion)
            self.tree.bind('<Leave>', self._on_tree_leave)

            self.empty_canvas = tk.Canvas(holder, bg=CARD, highlightthickness=0, bd=0)
            self.empty_canvas.bind('<Configure>', self._draw_empty)

            preview_panel = RoundedPanel(content, padx=1, pady=1, radius=12, height=140)
            preview_panel.grid(row=1, column=0, sticky='ew', pady=(10, 0))
            pbody = preview_panel.body
            pbody.rowconfigure(0, weight=1)
            pbody.columnconfigure(0, weight=1)
            self.preview = tk.Text(pbody, wrap='word', bd=0, highlightthickness=0,
                                   bg=CARD, fg=INK, state='disabled',
                                   selectbackground='#e4e4e7', selectforeground=INK,
                                   font=(UI_FONT, 10), padx=14, pady=10)
            self.preview.grid(row=0, column=0, sticky='nsew')
            self.preview.tag_configure('hit', background='#fde68a')
            self.preview.tag_configure('placeholder', foreground=SUBTLE,
                                       font=(UI_FONT, 10))
            pscroll = ttk.Scrollbar(pbody, orient='vertical',
                                    command=self.preview.yview)
            pscroll.grid(row=0, column=1, sticky='ns')
            self.preview.configure(yscrollcommand=pscroll.set)

        def _on_tree_motion(self, event):
            try:
                row = self.tree.identify_row(event.y)
            except Exception:
                row = ''
            if row == (self._hover_row or ''):
                return
            old = self._hover_row
            self._hover_row = row or None
            try:
                if old and self.tree.exists(old):
                    self.tree.item(old, tags=())
                if row:
                    self.tree.item(row, tags=('hover',))
            except Exception:
                pass

        def _on_tree_leave(self, _event=None):
            old = self._hover_row
            self._hover_row = None
            try:
                if old and self.tree.exists(old):
                    self.tree.item(old, tags=())
            except Exception:
                pass

        def _draw_empty(self, _event=None):
            try:
                c = self.empty_canvas
                w, h = c.winfo_width(), c.winfo_height()
                if w < 40 or h < 40:
                    return
                c.delete('all')
                c.create_text(w / 2.0, h / 2.0 - 8, text='这里还没有条目',
                              fill='#52525b', font=(UI_FONT, 12, 'bold'))
                c.create_text(w / 2.0, h / 2.0 + 16,
                              text='回到仓库页搜索、导入，或点右上角「＋ 新建」记一条',
                              fill=SUBTLE, font=(UI_FONT, 9))
            except Exception:
                pass

        def _refresh_empty(self):
            try:
                if self.tree.get_children():
                    self.empty_canvas.place_forget()
                else:
                    self.empty_canvas.place(relx=0, rely=0, relwidth=1, relheight=1)
                    self.empty_canvas.lift()
                    self.empty_canvas.after_idle(self._draw_empty)
            except Exception:
                pass

        def _on_select(self, _event=None):
            selection = self.tree.selection()
            rows = getattr(self, '_rows', [])
            if not selection:
                return
            try:
                index = self.tree.index(selection[0])
            except Exception:
                return
            if index < 0 or index >= len(rows):
                return
            item = rows[index]
            title_text = (item.get('title') or '').strip()
            body_text = (item.get('content') or '').strip()[:6000] or '（没有正文）'
            src_text = str(item.get('source') or '').strip()
            prov_text = provenance_preview(item)
            if not prov_text and src_text:
                prov_text = '来源：' + src_text
            meta_line = (prov_text + '\n\n') if prov_text else ''
            content = ((title_text + '\n\n' + meta_line + body_text)
                       if title_text else (meta_line + body_text))
            widget = self.preview
            widget.configure(state='normal')
            widget.delete('1.0', 'end')
            widget.insert('1.0', content)
            low = content.lower()
            for gram in (item.get('matched') or []):
                gram = str(gram or '').strip()
                if len(gram) < 2:
                    continue
                start = 0
                needle = gram.lower()
                while True:
                    pos = low.find(needle, start)
                    if pos < 0:
                        break
                    widget.tag_add('hit', '1.0 + %d chars' % pos,
                                   '1.0 + %d chars' % (pos + len(gram)))
                    start = pos + len(needle)
            widget.configure(state='disabled')
            widget.see('1.0')

        def _open_selected(self, _event=None):
            selection = self.tree.selection()
            if selection:
                self.app.open_editor(int(selection[0]))

        def load(self, loader, title):
            self._loader = loader
            self.base_title = title
            try:
                items = loader()
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '读取条目失败：%s' % exc)
                items = []
            self.tree.delete(*self.tree.get_children())
            self._rows = []
            try:
                self.preview.configure(state='normal')
                self.preview.delete('1.0', 'end')
                self.preview.insert('1.0', '选中上面任意一条，在这里预览标题、来源与正文。',
                                    ('placeholder',))
                self.preview.configure(state='disabled')
            except Exception:
                pass
            try:
                dict_items = [dict(row) for row in items]
                try:
                    attach_provenance(self.app.store, dict_items)
                except Exception:
                    pass
                for item in dict_items:
                    self._rows.append(item)
                    star = '★ ' if item.get('starred') else ''
                    warn = '⚠ ' if is_stale(tags_of_row(item)) else ''
                    self.tree.insert('', 'end', iid=str(item['id']), values=(
                        star + warn + (item.get('title') or '未命名'),
                        item.get('category_name') or '收件箱',
                        pretty_tags(item.get('tags_text')),
                        provenance_display(item),
                        (item.get('updated_at') or '')[0:16]))
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '列表加载失败：%s' % exc)
            self._hover_row = None
            self._refresh_empty()
            self.title_var.set('%s · %d 条' % (title, len(items)))

        def reload(self):
            if self._loader is not None:
                self.load(self._loader, self.base_title)

    class EditDialog(tk.Toplevel):
        def __init__(self, app, item_id=None):
            super().__init__(app.root)
            self.app = app
            self.item_id = item_id
            self.title('编辑条目' if item_id else '新建知识点')
            self.geometry('840x660')
            self.transient(app.root)
            self.grab_set()
            self.configure(bg=BG)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(2, weight=1)

            row = app.store.item(item_id) if item_id else None

            head = tk.Frame(self, bg=BG)
            head.grid(row=0, column=0, sticky='ew', padx=18, pady=(14, 0))
            head.columnconfigure(0, weight=1)
            tk.Label(head, text='标题', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=0, sticky='w')
            self.title_var = tk.StringVar(value=(row['title'] if row else ''))
            tk.Entry(head, textvariable=self.title_var, bd=0, highlightbackground=LINE,
                     highlightthickness=1, font=('Microsoft YaHei UI', 11)).grid(
                row=1, column=0, sticky='ew', ipady=6, pady=(4, 10))

            body = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            body.grid(row=2, column=0, sticky='nsew', padx=18)
            body.rowconfigure(0, weight=1)
            body.columnconfigure(0, weight=1)
            self.content_text = tk.Text(body, wrap='word', bd=0, highlightthickness=0,
                                        bg=CARD, fg='#222222',
                                        font=('Microsoft YaHei UI', 11), padx=10, pady=8)
            self.content_text.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(body, orient='vertical', command=self.content_text.yview)
            self.content_text.configure(yscrollcommand=scroll.set)
            scroll.grid(row=0, column=1, sticky='ns')
            if row:
                self.content_text.insert('1.0', row['content'] or '')

            meta = tk.Frame(self, bg=BG)
            meta.grid(row=3, column=0, sticky='ew', padx=18, pady=(12, 0))
            meta.columnconfigure(3, weight=1)
            tk.Label(meta, text='分类', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=0, sticky='w')
            names = [item['name'] for item in app.store.categories()]
            self.cat_var = tk.StringVar(
                value=(row['category_name'] or '') if row else '')
            self.cat_box = ttk.Combobox(meta, textvariable=self.cat_var, values=names, width=16)
            self.cat_box.grid(row=0, column=1, sticky='w', padx=(6, 18))
            tk.Label(meta, text='标签', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=0, column=2, sticky='w')
            existing_tags = _split_tags(row['tags_text']) if row else []
            self.tags_var = tk.StringVar(value=', '.join(
                tag for tag in existing_tags if not tag.startswith(REMINDER_PREFIX)))
            tk.Entry(meta, textvariable=self.tags_var, bd=0, highlightbackground=LINE,
                     highlightthickness=1).grid(row=0, column=3, sticky='ew',
                                                padx=(6, 0), ipady=4)
            self.star_var = tk.BooleanVar(value=bool(row['starred']) if row else False)
            if row:
                ttk.Checkbutton(meta, text='星标', variable=self.star_var).grid(
                    row=0, column=4, padx=(12, 0))
            reminder_text = parse_reminder(existing_tags) if row else ''
            tk.Label(meta, text='提醒时间', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=0, sticky='w', pady=(8, 0))
            self.reminder_var = tk.StringVar(value=reminder_text)
            tk.Entry(meta, textvariable=self.reminder_var, width=18, bd=0,
                     highlightbackground=LINE, highlightthickness=1).grid(
                row=1, column=1, sticky='w', padx=(6, 6), pady=(8, 0), ipady=3)
            ttk.Button(meta, text='选择…', width=6,
                       command=lambda: DatePickerPopup(self, self.reminder_var)).grid(
                row=1, column=2, sticky='w', padx=(0, 10), pady=(8, 0))
            tk.Label(meta, text='留空不提醒', bg=BG, fg='#999999',
                     font=('Microsoft YaHei UI', 9)).grid(
                row=1, column=3, columnspan=2, sticky='w', pady=(8, 0))
            tk.Label(meta, text='来源', bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(
                row=2, column=0, sticky='w', pady=(8, 0))
            self.source_var = tk.StringVar(
                value=((row['source'] or '') if row else '手写'))
            tk.Entry(meta, textvariable=self.source_var, bd=0,
                     highlightbackground=LINE, highlightthickness=1).grid(
                row=2, column=1, columnspan=4, sticky='ew', padx=(6, 0),
                pady=(8, 0), ipady=3)
            if row:
                try:
                    links_text = link_summary(app.store, item_id)
                except Exception:
                    links_text = ''
                if links_text:
                    tk.Label(meta, text=links_text, bg=BG, fg=ACCENT,
                             font=('Microsoft YaHei UI', 9), anchor='w',
                             justify='left').grid(
                        row=3, column=0, columnspan=5, sticky='w', pady=(8, 0))

            tk.Label(self, text='分类留空 = 收件箱；直接输入新名字会在保存时创建分类。',
                     bg=BG, fg='#999999', font=('Microsoft YaHei UI', 9)).grid(
                row=4, column=0, sticky='w', padx=20, pady=(6, 0))
            self.status_var = tk.StringVar(value='')
            tk.Label(self, textvariable=self.status_var, bg=BG, fg=MUTED,
                     font=('Microsoft YaHei UI', 9)).grid(row=5, column=0, sticky='w', padx=20)

            buttons = tk.Frame(self, bg=BG)
            buttons.grid(row=6, column=0, sticky='ew', padx=18, pady=(8, 14))
            self.suggest_btn = ttk.Button(buttons, text='AI 建议分类', command=self.suggest)
            self.suggest_btn.pack(side='left')
            ttk.Button(buttons, text='保存（Ctrl+S）', command=self.save).pack(side='right')
            ttk.Button(buttons, text='取消', command=self.destroy).pack(side='right', padx=(0, 8))
            if row:
                ttk.Button(buttons, text='删除', command=self.delete).pack(
                    side='right', padx=(0, 8))

            self.bind('<Control-s>', lambda _e: self.save())
            self.bind('<Escape>', lambda _e: self.destroy())
            self.after(60, self._focus)

        def _focus(self):
            self.content_text.focus_set()
            self.content_text.mark_set('insert', '1.0')

        def suggest(self):
            content = self.content_text.get('1.0', 'end-1c').strip()
            if not content:
                self.status_var.set('先写点内容，再让 AI 归类。')
                return
            title = self.title_var.get().strip()
            categories = [item['name'] for item in self.app.store.categories()]
            tags = [item['name'] for item in self.app.store.tags_with_counts(20)]
            self.suggest_btn.configure(state='disabled')
            s = self.app.settings
            c_kind, c_model = task_model(s, 'classify')
            cfg = None
            local_model = None
            if c_kind == 'local' and c_model:
                local_model = c_model
                label = c_model
            elif c_kind == 'api' and c_model:
                cfg = api_config_with_model(ai_config(s), c_model)
                label = ('云端 API · ' + c_model) if cfg else self.app.ollama.chat_model
                if not cfg:
                    c_kind = ''
            else:
                label = self.app.ollama.chat_model
            self.status_var.set('AI 归类中（%s）…' % label)

            def work():
                if c_kind == 'api' and cfg:
                    try:
                        data = api_classify(cfg, title, content, categories, tags)
                        error = None
                    except Exception as exc:
                        data, error = None, str(exc)
                elif c_kind == 'local' and local_model:
                    try:
                        data = self.app.ollama.classify(title, content, categories, tags,
                                                        model=local_model)
                        error = None
                    except Exception as exc:
                        data, error = None, str(exc)
                else:
                    try:
                        data, error = self.app.ollama.classify(title, content, categories, tags), None
                    except Exception as exc:
                        config = ai_config(s)
                        if not config:
                            data, error = None, str(exc)
                        else:
                            try:
                                data = api_classify(config, title, content, categories, tags)
                                error = None
                            except Exception as exc2:
                                data, error = None, str(exc2)
                self.app.root.after(0, lambda: self._suggest_done(data, error, categories))
            threading.Thread(target=work, daemon=True).start()

        def _suggest_done(self, data, error, categories):
            self.suggest_btn.configure(state='normal')
            if error or not data:
                self.status_var.set('AI 归类失败：%s' % str(error or '空结果')[:100])
                return
            category = data.get('category') or ''
            if category:
                self.cat_var.set(category)
            if data.get('tags'):
                self.tags_var.set('、'.join(data['tags']))
            extra = '（新分类，保存时创建）' if category and category not in categories else ''
            self.status_var.set('建议：%s · %s%s　置信度 %.2f　·　尚未保存' % (
                category or '未定', '、'.join(data.get('tags') or []) or '无标签',
                extra, data.get('confidence', 0)))

        def save(self):
            title = self.title_var.get().strip()
            content = self.content_text.get('1.0', 'end-1c').strip()
            if not title and not content:
                messagebox.showinfo(APP_TITLE, '标题和内容不能都为空。', parent=self)
                return
            category_name = self.cat_var.get().strip()
            category_id = None
            if category_name and category_name not in ('收件箱', '（收件箱）'):
                category_id = self.app.store.category_by_name(category_name)['id']
            tags = [tag for tag in _split_tags(self.tags_var.get())
                    if not tag.startswith(REMINDER_PREFIX)]
            try:
                reminder = validate_reminder(self.reminder_var.get())
            except ValueError:
                messagebox.showinfo(
                    APP_TITLE, '提醒时间格式应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM。',
                    parent=self)
                return
            if reminder:
                tags.append(REMINDER_PREFIX + reminder)
            try:
                src = self.source_var.get().strip()
                if self.item_id is None:
                    _item_id, created = self.app.store.add_item(
                        title, content, category_id, tags, source=src or '手写')
                    if not created:
                        messagebox.showinfo(APP_TITLE, '仓库里已有相同内容，没有重复添加。',
                                            parent=self)
                else:
                    self.app.store.save_item(self.item_id, title, content, category_id, tags,
                                             source=src, starred=self.star_var.get())
            except Exception as exc:
                messagebox.showerror(APP_TITLE, '保存失败：%s' % exc, parent=self)
                return
            self.app.after_change('已保存：%s' % (title or derive_title(content)))
            if reminder and reminder[:10] <= local_today():
                self.app.root.after(400, self.app.check_reminders)
            self.destroy()

        def delete(self):
            if not self.item_id:
                return
            if not messagebox.askyesno(APP_TITLE, '删除这一条？不可撤销。', parent=self):
                return
            self.app.store.delete_item(self.item_id)
            self.app.after_change('已删除。')
            self.destroy()
    root = tk.Tk()
    if background:
        try:
            root.withdraw()
        except tk.TclError:
            pass
    try:
        dpi = root.winfo_fpixels('1i')
        root.tk.call('tk', 'scaling', dpi / 72.0)
    except tk.TclError:
        pass
    App(root)
    if not background:
        try:
            root.lift()
            root.focus_force()
            root.attributes('-topmost', True)
            root.after(400, lambda: root.attributes('-topmost', False))
        except tk.TclError:
            pass
    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())