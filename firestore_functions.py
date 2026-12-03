import re
import time
import streamlit as st
import pandas as pd
import os
import json
import firebase_admin
from firebase_admin import credentials, firestore

# 🔧 เพิ่ม: ค่าคงที่กลางสำหรับการเขียนเป็นก้อน (batch) — Firestore จำกัดสูงสุด 500 operation ต่อ
# batch เดียว ตั้งไว้ที่ขอบบนนี้ตรงๆ (ไม่เผื่อ margin เหมือนเดิมที่ใช้ 400) เพราะแต่ละ batch ในไฟล์นี้
# มีแค่ operation ประเภทเดียว (set หรือ delete หรือ update) ไม่เคยผสมกับ operation อื่นในก้อนเดียวกัน
# ส่วน timeout/retry กันเคส network ช้าหรือหลุดกลางทางที่ทำให้ job ค้างไม่ยอม fail (เช่นที่เคยเกิดกับ
# daily_scan.py ค้างเกิน 30 นาที) — retry จำกัดจำนวนครั้งเสมอ ไม่ retry ไม่จำกัด
_FIRESTORE_BATCH_LIMIT = 500
_FIRESTORE_BATCH_TIMEOUT_SEC = 30
_FIRESTORE_BATCH_MAX_RETRIES = 3


def _commit_batch_with_retry(batch, timeout=_FIRESTORE_BATCH_TIMEOUT_SEC,
                              max_retries=_FIRESTORE_BATCH_MAX_RETRIES):
    """
    เรียก batch.commit() พร้อม timeout และ retry จำนวนจำกัด (ไม่ retry ไม่จำกัดครั้ง กัน job ค้าง
    ไปเรื่อยๆ ถ้า Firestore ตอบช้า/หลุดกลางทาง) ถ้าครบจำนวนครั้งแล้วยังไม่สำเร็จ ให้ raise exception
    ตัวล่าสุดออกไปให้ผู้เรียกจัดการต่อ (ส่วนใหญ่ถูก try/except ครอบไว้อีกชั้นที่ระดับฟังก์ชันบน)
    """
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            return batch.commit(timeout=timeout)
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                print(f"⚠️ batch.commit() ไม่สำเร็จ (ครั้งที่ {attempt}/{max_retries}): {e} — ลองใหม่...")
                time.sleep(min(2 ** attempt, 10))  # exponential backoff สั้นๆ (2s, 4s, 8s สูงสุด 10s)
    raise last_err


# 🔧 แก้บั๊ก: ค่าตัวเลขที่มาจาก pandas/numpy (เช่น np.int64, np.float64 จาก .sum()/.iloc[]) เขียนลง
# Firestore ตรงๆ ไม่ได้ ('Cannot convert to a Firestore Value' ... 'Invalid type') เพราะ SDK รู้จัก
# แค่ type พื้นฐานของ Python เท่านั้น (int, float, str, bool, ...) ต่างจาก gspread เดิมที่ส่งเป็น
# ข้อความไปที่ Google Sheets API เสมอเลยไม่เจอปัญหานี้ ฟังก์ชันนี้แปลงค่า numpy scalar กลับเป็น
# native Python type ก่อนเขียนทุกจุด (.item() คือวิธีมาตรฐานของ numpy สำหรับแปลงกลับ)
def _to_firestore_safe(value):
    if isinstance(value, dict):
        return {k: _to_firestore_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_firestore_safe(v) for v in value]
    if hasattr(value, 'item') and not isinstance(value, (str, bytes)):
        try:
            return value.item()
        except Exception:
            return value
    return value

# ==========================================================
# ชั้นเชื่อมต่อ Firebase (แทนที่ get_gsheet_client เดิม)
# ==========================================================

@st.cache_resource(show_spinner=False)
def get_firestore_client():
    try:
        if not firebase_admin._apps:
            if 'FIREBASE_APPLICATION_CREDENTIALS' in os.environ:
                creds_dict = json.loads(os.environ['FIREBASE_APPLICATION_CREDENTIALS'])
            else:
                creds_dict = dict(st.secrets["firebase_service_account"])
            cred = credentials.Certificate(creds_dict)
            firebase_admin.initialize_app(cred)
        return firestore.client()
    except Exception as e:
        print(f"Error เชื่อมต่อ Firebase: {e}")
        raise e

# alias ให้ชื่อเดียวกับของเดิม เพื่อให้ทุกไฟล์ (App.py, tab_*.py) ที่เคยเรียก
# get_gsheet_client() ยังทำงานได้เหมือนเดิมโดยไม่ต้องแก้ไฟล์เหล่านั้นเลย
def get_gsheet_client():
    return get_firestore_client()


def get_active_sheet_name():
    return st.session_state.get('active_sheet_name', 'MyStockData')


# ==========================================================
# ตัวเลียนแบบ gspread Worksheet ด้วย Firestore
#
# โครงสร้างข้อมูลใน Firestore: users/{sheet_name}/{worksheet_name}/{doc}
# gspread ไม่มีแนวคิด "เลขแถว/เลขคอลัมน์" ใน Firestore (เป็น document แต่ละใบ)
# จึงต้องจำลองขึ้นมาเอง:
#   - document พิเศษชื่อ "_meta" เก็บ {"columns": [...], "next_seq": N} แทน "หัวตาราง"
#     ของ gspread (คอลัมน์ที่ 1 = columns[0], แถวที่ 1 = columns ทั้งหมด)
#   - แต่ละ "แถวข้อมูล" คือ 1 document ชื่อ = เลขลำดับ (_seq) ที่เพิ่มขึ้นเรื่อยๆ ตอน append
#     แถวที่ 2 ของ gspread (แถวข้อมูลแรก) = document ที่มี _seq=0, แถวที่ 3 = _seq=1, ...
#     (แถวที่ 1 ถูกกันไว้ให้ "หัวตาราง" เหมือน gspread เสมอ)
#   - เรียงลำดับด้วย query .order_by('_seq') ซึ่ง Firestore จะไม่คืน document ที่ไม่มี
#     field นี้ (เช่น "_meta") มาด้วยโดยอัตโนมัติอยู่แล้ว
# ทุก method ในคลาสนี้ query ข้อมูลสดจาก Firestore ทุกครั้ง (ไม่ cache ข้อมูลไว้ในตัว
# object) เพื่อกันบั๊กเรื่องเลขแถวเพี้ยนจากการที่ object นี้ถูกแชร์ข้ามผู้ใช้/เซสชัน
# (get_cached_worksheet cache ตัว object นี้ไว้ 5 นาที ใช้ร่วมกันทุกคนที่เปิดชีตเดียวกัน)
#
# 🔧 แก้บั๊ก (Firestore reads สูงเกินไป): get_cached_worksheet (@st.cache_resource) จำได้แค่
# "ตัว collection reference" เท่านั้น — แต่ get_all_records()/get_all_values() ที่เรียกผ่านมันยัง
# ยิง .stream() อ่านข้อมูลจริงใหม่ทุกครั้งที่ถูกเรียก (คนละชั้นกับ Google Sheets ที่ 1 ชีต = 1 API
# call เสมอ ไม่ว่าจะกี่แถว — Firestore เก็บทีละแถวเป็น document แยกกัน อ่าน 100 แถว = 100 reads)
# เพิ่ม cache ชั้น "ข้อมูล" (@st.cache_data ttl=300) ไว้เฉพาะ path อ่านเพื่อแสดงผล
# (get_all_records/get_all_values ผ่าน _fetch_rows_for_display) โดยตั้งใจ "ไม่" ใช้กับ path ที่ใช้
# หาตำแหน่งแถวก่อนเขียน (find/update_cell/update/delete_rows ยังเรียก _fetch_rows() สดเหมือนเดิม
# ทุกครั้ง) เพราะถ้า cache ไว้ path เขียนอาจเจอ index เพี้ยนจากข้อมูลเก่าที่ยังไม่หมดอายุ cache — ทุก
# method ที่เขียน (append_rows/update_cell/update/delete_rows/clear) เรียก _invalidate_cache()
# ล้าง cache entry ของชีตนั้นทันทีหลังเขียนเสร็จ กันข้อมูลค้างข้ามไปถึง 5 นาที
# ==========================================================

@st.cache_data(ttl=300, show_spinner=False)
def _fetch_rows_cached(_client, spreadsheet_name, worksheet_name):
    collection_ref = _client.collection('users').document(spreadsheet_name).collection(worksheet_name)
    docs = collection_ref.order_by('_seq').stream()
    rows = []
    for doc in docs:
        if doc.id == '_meta':
            continue
        data = dict(doc.to_dict() or {})
        data.pop('_seq', None)
        rows.append({'doc_id': doc.id, 'data': data})
    return rows


class _FirestoreCell:
    """เลียนแบบ gspread.Cell แบบพื้นฐาน (มีแค่ .row/.col/.value ที่โค้ดเดิมใช้จริง)"""
    def __init__(self, row, col, value):
        self.row = row
        self.col = col
        self.value = value


class FirestoreWorksheet:
    """
    เลียนแบบ method หลักของ gspread Worksheet เพื่อให้โค้ดเดิมในไฟล์อื่นที่เรียก
    sheet.get_all_records(), sheet.append_row()/append_rows(), sheet.update_cell(),
    sheet.update(), sheet.find(), sheet.delete_rows(), sheet.row_values(),
    sheet.get_all_values(), sheet.clear() ยังทำงานได้เหมือนเดิม ไม่ต้องแก้ไฟล์เหล่านั้น
    """

    _CELL_RE = re.compile(r'^([A-Za-z]+)(\d+)$')

    def __init__(self, client, collection_ref, spreadsheet_name=None, worksheet_name=None):
        self._client = client
        self._collection = collection_ref
        self._meta_ref = collection_ref.document('_meta')
        self._spreadsheet_name = spreadsheet_name
        self._worksheet_name = worksheet_name

    # --------------------------------------------------------
    # helper ภายใน
    # --------------------------------------------------------
    def _get_columns(self):
        snap = self._meta_ref.get()
        meta = snap.to_dict() if snap.exists else {}
        return list(meta.get('columns', []))

    def _fetch_rows_for_display(self):
        """
        เหมือน _fetch_rows() แต่ผ่าน cache ข้อมูล (@st.cache_data ttl=300) — ใช้เฉพาะ path อ่าน
        เพื่อแสดงผล (get_all_records/get_all_values) เท่านั้น ห้ามใช้กับ path ที่ต้องหาตำแหน่งแถว
        ก่อนเขียน (find/update_cell/update/delete_rows ต้องเรียก _fetch_rows() สดเสมอ ไม่งั้นเสี่ยง
        แก้ผิดแถวถ้าข้อมูลเพิ่งถูกเขียนโดยคนอื่นแต่ cache ยังไม่หมดอายุ)
        """
        if self._spreadsheet_name is None or self._worksheet_name is None:
            # กันเหนียว: ถ้าไม่มีชื่อชีต (สร้าง FirestoreWorksheet ตรงๆ ไม่ผ่าน get_cached_worksheet)
            # ให้ตกกลับไปอ่านสดเหมือนเดิม แทนที่จะ cache ผิด key
            return self._fetch_rows()
        return _fetch_rows_cached(self._client, self._spreadsheet_name, self._worksheet_name)

    def _invalidate_cache(self):
        """เรียกหลังเขียนข้อมูลทุกครั้ง (append/update/delete/clear) ล้าง cache ข้อมูลของชีตนี้ทันที
        กันหน้าจอแสดงข้อมูลเก่าค้างไปจนกว่า cache จะหมดอายุเอง (สูงสุด 5 นาที)"""
        if self._spreadsheet_name is not None and self._worksheet_name is not None:
            _fetch_rows_cached.clear(self._client, self._spreadsheet_name, self._worksheet_name)

    def _fetch_rows(self):
        """คืน list ของ {'doc_id':..., 'data':...} เรียงตามลำดับที่ถูก append (เหมือนแถวใน gspread)"""
        docs = self._collection.order_by('_seq').stream()
        rows = []
        for doc in docs:
            if doc.id == '_meta':
                continue
            data = dict(doc.to_dict() or {})
            data.pop('_seq', None)
            rows.append({'doc_id': doc.id, 'data': data})
        return rows

    def _ensure_columns(self, columns):
        if columns:
            self._meta_ref.set({'columns': list(columns)}, merge=True)

    def _reserve_seq_range(self, count):
        """
        🔧 แก้บั๊ก (ประสิทธิภาพ): เดิม append_rows() เรียก _next_seq() ทีละแถว แถวละ 1 transaction
        (1 อ่าน + 1 เขียนไปที่ document _meta) แยกจากตัวข้อมูลจริงอีก 1 เขียน รวม 472 แถว = เกือบ
        1,000 ครั้งที่ต้องรอ round-trip เครือข่ายทีละครั้ง (บันทึกผลสแกนหุ้นรายวันช้าจาก 2-6 นาที
        เป็นเกือบ 20 นาที) ตอนนี้ "จอง" ช่วงเลขลำดับทั้งก้อนด้วย transaction เดียว (อ่าน next_seq
        ปัจจุบันครั้งเดียว แล้วขยับไปข้างหน้าทีเดียว count ค่า) คืนเลขเริ่มต้นของช่วงกลับไปให้ผู้เรียก
        ไปใช้กับทุกแถวในก้อนเดียวกัน ยังคง atomic เหมือนเดิม (กันสองคนเขียนพร้อมกันได้เลขซ้ำ) แค่ไม่ต้อง
        เปิด transaction ใหม่ทุกแถวอีกต่อไป
        """
        if count <= 0:
            return 0
        meta_ref = self._meta_ref

        @firestore.transactional
        def _txn(transaction):
            snap = meta_ref.get(transaction=transaction)
            meta = snap.to_dict() if snap.exists else {}
            start = meta.get('next_seq', 0)
            transaction.set(meta_ref, {'next_seq': start + count}, merge=True)
            return start

        return _txn(self._client.transaction())

    def _commit_in_batches(self, doc_data_by_ref):
        """เขียนหลาย document พร้อมกันเป็นก้อนๆ ละไม่เกิน 500 (ขีดจำกัดสูงสุดของ Firestore ต่อ batch)
        แทนการ .set() ทีละ document ทีละ round-trip เหมือนเดิม — แต่ละก้อนมี timeout + retry จำกัด
        จำนวนครั้ง (ดู _commit_batch_with_retry) กัน job ค้างถ้า network ช้า/หลุดกลางทาง"""
        items = list(doc_data_by_ref.items())
        for i in range(0, len(items), _FIRESTORE_BATCH_LIMIT):
            batch = self._client.batch()
            for ref, data in items[i:i + _FIRESTORE_BATCH_LIMIT]:
                batch.set(ref, data)
            _commit_batch_with_retry(batch)

    def _delete_all_docs(self):
        refs = [d.reference for d in self._collection.stream()]
        for i in range(0, len(refs), _FIRESTORE_BATCH_LIMIT):
            batch = self._client.batch()
            for ref in refs[i:i + _FIRESTORE_BATCH_LIMIT]:
                batch.delete(ref)
            _commit_batch_with_retry(batch)

    def update_cells_batch(self, cell_updates):
        """
        🆕 อัปเดตหลายเซลล์ (อาจกระจายอยู่หลายแถว) ในการเขียนครั้งเดียวเป็นก้อนๆ (batch) แทนการเรียก
        update_cell() ทีละเซลล์ — รับ list ของ (row, col, value) (เลขแถว/คอลัมน์แบบเดียวกับ
        update_cell()) คืนค่าจำนวนเซลล์ที่อัปเดตสำเร็จ
        🔧 แก้บั๊ก (ประสิทธิภาพ): update_cell() เดิมเรียก self._fetch_rows() (อ่านทั้ง collection สด
        ทุกครั้ง ไม่ผ่าน cache) ใหม่ทุกครั้งที่ถูกเรียก 1 เซลล์ ถ้ามี N เซลล์ที่ต้องอัปเดต (เช่น
        resolve_pending_signals() ที่อัปเดต Return_30D/60D/90D ของหลายแถวพร้อมกัน) จะกลายเป็นอ่านทั้ง
        collection ซ้ำ N ครั้ง + เขียนทีละ round-trip อีก N ครั้ง — ถ้า Signal_History สะสมมาหลายพัน
        แถว นี่คือสาเหตุหลักที่ทำให้ job ค้างนานผิดปกติ ตอนนี้อ่านครั้งเดียว (fetch_rows ครั้งเดียว)
        แล้วรวมเป็น batch.update() (อัปเดตเฉพาะ field ที่ระบุ ไม่ใช่ batch.set() ที่จะเขียนทับทั้ง
        document) ก้อนละไม่เกิน 500 พร้อม timeout/retry เหมือน _commit_in_batches()
        """
        if not cell_updates:
            return 0
        rows = self._fetch_rows()
        columns = self._get_columns()

        updates_by_doc_id = {}
        for row, col, value in cell_updates:
            idx = row - 2
            if idx < 0 or idx >= len(rows):
                continue
            if col < 1 or col > len(columns):
                continue
            field_name = columns[col - 1]
            doc_id = rows[idx]['doc_id']
            updates_by_doc_id.setdefault(doc_id, {})[field_name] = _to_firestore_safe(value)

        if not updates_by_doc_id:
            return 0

        items = list(updates_by_doc_id.items())
        updated = 0
        for i in range(0, len(items), _FIRESTORE_BATCH_LIMIT):
            batch = self._client.batch()
            chunk = items[i:i + _FIRESTORE_BATCH_LIMIT]
            for doc_id, fields in chunk:
                batch.update(self._collection.document(doc_id), fields)
            _commit_batch_with_retry(batch)
            updated += len(chunk)

        self._invalidate_cache()
        return updated

    @classmethod
    def _col_to_idx(cls, letters):
        idx = 0
        for ch in letters.upper():
            idx = idx * 26 + (ord(ch) - ord('A') + 1)
        return idx

    @classmethod
    def _parse_cell_ref(cls, ref):
        m = cls._CELL_RE.match(ref.strip())
        if not m:
            raise ValueError(f"ตำแหน่งเซลล์ไม่ถูกต้อง: {ref}")
        col_letters, row_str = m.groups()
        return cls._col_to_idx(col_letters), int(row_str)

    # --------------------------------------------------------
    # อ่านข้อมูล
    # --------------------------------------------------------
    def get_all_records(self):
        return [r['data'] for r in self._fetch_rows_for_display()]

    def get_all_values(self):
        columns = self._get_columns()
        values = [columns]
        for r in self._fetch_rows_for_display():
            values.append([r['data'].get(c, '') for c in columns])
        return values

    def row_values(self, row):
        columns = self._get_columns()
        if row == 1:
            return columns
        rows = self._fetch_rows()
        idx = row - 2
        if idx < 0 or idx >= len(rows):
            return []
        data = rows[idx]['data']
        return [data.get(c, '') for c in columns] if columns else list(data.values())

    def col_values(self, col):
        """เลียนแบบ gspread Worksheet.col_values(col) — คืนค่าทุกแถวของคอลัมน์ที่ระบุ (นับจาก 1) รวม
        แถวหัวตาราง (row 1) เป็นสมาชิกตัวแรกเหมือน gspread จริง เรียก _fetch_rows() แบบสดเสมอ (ไม่ผ่าน
        cache) เพราะโค้ดที่เรียกใช้ (เช่น หน้าสหกรณ์/ประกันสังคม/ประกันบำนาญ) ใช้ผลลัพธ์นี้หาตำแหน่งแถว
        ก่อนตัดสินใจอัปเดตหรือเพิ่มแถวใหม่ ต้องเห็นข้อมูลล่าสุดจริงๆ ไม่ใช่ค่าที่ cache ไว้"""
        columns = self._get_columns()
        if col < 1 or col > len(columns):
            return []
        field_name = columns[col - 1]
        rows = self._fetch_rows()
        return [field_name] + [r['data'].get(field_name, '') for r in rows]

    def find(self, query):
        columns = self._get_columns()
        for i, r in enumerate(self._fetch_rows()):
            data = r['data']
            cols_to_check = columns if columns else list(data.keys())
            for col_idx, col_name in enumerate(cols_to_check, start=1):
                if str(data.get(col_name, '')) == str(query):
                    return _FirestoreCell(row=i + 2, col=col_idx, value=query)
        return None

    # --------------------------------------------------------
    # เขียนข้อมูล
    # --------------------------------------------------------
    def append_rows(self, rows, columns=None):
        if not rows:
            return
        if columns is None:
            if isinstance(rows[0], dict):
                columns = list(rows[0].keys())
            else:
                raise ValueError("append_rows กับข้อมูลแบบ list ต้องระบุ columns=[...] ด้วย")
        self._ensure_columns(columns)

        start_seq = self._reserve_seq_range(len(rows))
        doc_data_by_ref = {}
        for offset, row in enumerate(rows):
            # เติม '' ให้คอลัมน์ที่ไม่ได้ส่งค่ามาเสมอ (เช่น add_to_watchlist ส่งมาแค่ 4 ค่า
            # ทั้งที่หัวตารางมี 7 คอลัมน์) ให้ตรงกับ gspread จริงที่เซลล์ว่างอ่านกลับมาเป็น '' เสมอ
            # ไม่ใช่ field หายไปเลยจาก document (ต่างจาก dict(zip(...)) ที่ตัดคอลัมน์ส่วนเกินทิ้ง)
            if isinstance(row, dict):
                row_dict = {c: row.get(c, '') for c in columns}
            else:
                row_dict = {c: (row[i] if i < len(row) else '') for i, c in enumerate(columns)}
            seq = start_seq + offset
            doc_data = _to_firestore_safe(dict(row_dict))
            doc_data['_seq'] = seq
            doc_data_by_ref[self._collection.document(str(seq))] = doc_data

        self._commit_in_batches(doc_data_by_ref)
        self._invalidate_cache()

    def append_row(self, values):
        columns = self._get_columns()
        if not columns:
            raise ValueError(
                "ยังไม่มีหัวตาราง (_meta.columns) ของ worksheet นี้ — "
                "ต้องทำ migration ก่อน หรือเรียก append_rows(..., columns=[...]) ก่อนใช้ append_row()"
            )
        self.append_rows([values], columns=columns)

    def update_cell(self, row, col, value):
        rows = self._fetch_rows()
        idx = row - 2
        if idx < 0 or idx >= len(rows):
            raise IndexError(f"ไม่พบแถวที่ {row}")
        columns = self._get_columns()
        if col < 1 or col > len(columns):
            raise IndexError(f"ไม่พบคอลัมน์ที่ {col}")
        field_name = columns[col - 1]
        self._collection.document(rows[idx]['doc_id']).update({field_name: _to_firestore_safe(value)})
        self._invalidate_cache()

    def update(self, *args, **kwargs):
        """
        เลียนแบบ gspread Worksheet.update() ซึ่งรองรับได้หลายรูปแบบการเรียกในโค้ดเดิม:
          - update('A1', values)                          -> เขียนทับทั้งชีต (values[0]=หัวตาราง)
          - update(range_name='A1', values=values)         -> เหมือนกัน
          - update(values)                                 -> ไม่ระบุ range = เริ่มที่ A1 เหมือนกัน
          - update(range_name='C5:M5', values=[[...]])      -> แก้บางคอลัมน์ของแถวที่ 5 เท่านั้น
          - update(range_name='A7', values=[[...]])         -> แก้ทั้งแถวที่ 7 เริ่มจากคอลัมน์ A
        กติกา: ถ้า values มีมากกว่า 1 แถว และเริ่มที่แถว 1 (แถวหัวตาราง) ถือว่าเป็นการ
        "เขียนทับทั้งชีต" (ลบของเดิมทั้งหมดแล้วเขียนใหม่) เพราะเป็น pattern เดียวที่โค้ดเดิม
        ใช้กรณีนี้จริง (ไม่มีการอัปเดตหลายแถวพร้อมกันแบบเจาะจงเซลล์)
        """
        range_name = kwargs.get('range_name')
        values = kwargs.get('values')
        for a in args:
            if isinstance(a, str) and range_name is None:
                range_name = a
            elif isinstance(a, list) and values is None:
                values = a
        if not values:
            return

        if range_name:
            col_start, row_start = self._parse_cell_ref(range_name.split(':')[0])
        else:
            col_start, row_start = 1, 1

        if row_start == 1 and len(values) > 1:
            header = [str(v) for v in values[0]]
            self._replace_all(header, values[1:])
            return

        if row_start == 1:
            # เขียนแค่แถวหัวตารางแถวเดียว (ไม่พบการใช้งาน pattern นี้จริงในระบบ กันเหนียวไว้)
            self._meta_ref.set({'columns': list(values[0])}, merge=True)
            self._invalidate_cache()
            return

        rows = self._fetch_rows()
        idx = row_start - 2
        if idx < 0 or idx >= len(rows):
            raise IndexError(f"ไม่พบแถวที่ {row_start}")
        columns = self._get_columns()
        value_row = values[0]
        update_dict = {}
        for i, v in enumerate(value_row):
            col_idx = col_start + i
            if col_idx - 1 < len(columns):
                update_dict[columns[col_idx - 1]] = v
        self._collection.document(rows[idx]['doc_id']).update(_to_firestore_safe(update_dict))
        self._invalidate_cache()

    def _replace_all(self, header, data_rows):
        self._delete_all_docs()
        self._meta_ref.set({'columns': header, 'next_seq': 0})
        if data_rows:
            self.append_rows(data_rows, columns=header)
        self._invalidate_cache()

    def delete_rows(self, row):
        rows = self._fetch_rows()
        idx = row - 2
        if idx < 0 or idx >= len(rows):
            raise IndexError(f"ไม่พบแถวที่ {row}")
        self._collection.document(rows[idx]['doc_id']).delete()
        self._invalidate_cache()

    def clear(self):
        self._delete_all_docs()
        self._invalidate_cache()


@st.cache_resource(ttl=300, show_spinner=False)
def get_cached_worksheet(_client, spreadsheet_name, worksheet_name):
    collection_ref = _client.collection('users').document(spreadsheet_name).collection(worksheet_name)
    return FirestoreWorksheet(_client, collection_ref, spreadsheet_name, worksheet_name)


def get_worksheet_safely(client, spreadsheet_name, worksheet_name, retries=2, delay=1):
    try:
        return get_cached_worksheet(client, spreadsheet_name, worksheet_name)
    except Exception as e:
        st.error(f"❌ ไม่สามารถเชื่อมต่อ Firestore ได้: {e}")
        return None


# ==========================================================
# ฟังก์ชันบันทึกที่ต้องปรับ (ต้องระบุ columns เพราะ Firestore ไม่มี "หัวตาราง" แบบ Sheets)
# ==========================================================

def save_cash_to_gsheet(df):
    if df.empty:
        st.warning("ไม่มีข้อมูลที่จะบันทึก")
        return False
    try:
        client = get_gsheet_client()
        sheet = get_cached_worksheet(client, get_active_sheet_name(), "Cash_Flow")
        sheet.append_rows(df.values.tolist(), columns=df.columns.tolist())
        return True
    except Exception as e:
        st.error(f"เกิดข้อผิดพลาดในการบันทึก Cash_Flow: {e}")
        return False


def save_data_to_sheet(new_df, sheet_name):
    try:
        client = get_gsheet_client()
        sheet = get_cached_worksheet(client, get_active_sheet_name(), 'TFEX_History')
        cols = ["Trade_ID", "Date_Open", "Date_Close", "Series", "Status", "Size", "Open_Price",
                "Close_Price", "Realized", "Comm", "Net_Profit", "Win_Lose", "Reason"]
        new_df = new_df.reindex(columns=cols)
        sheet.append_rows(new_df.values.tolist(), columns=cols)
        st.cache_data.clear()
        st.success("เปิดสถานะสำเร็จ!")
        st.rerun()
        return True
    except Exception as e:
        st.error(f"บันทึกข้อมูลไม่สำเร็จ: {e}")
        return False
