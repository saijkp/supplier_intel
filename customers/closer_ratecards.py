"""Private uploads live beside the database, never in the application checkout."""
import io
import json
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timezone
from storage.database import connection_scope

MAX_BYTES = 10 * 1024 * 1024
MAX_CHARS = 60000

class Ratecards:
    def __init__(self, db_path):
        from config.settings import DB_PATH
        self.db_path = db_path or DB_PATH
        self.root = Path(self.db_path).resolve().parent / 'closer-ratecards'

    def list(self):
        with connection_scope(self.db_path) as c:
            return [dict(r) for r in c.execute('SELECT id,name,size,parsed_at FROM closer_ratecards ORDER BY name,id')]

    def summaries(self):
        with connection_scope(self.db_path) as c:
            result=[]
            remaining=100000
            for row in c.execute('SELECT name,summary FROM closer_ratecards ORDER BY name,id'):
                if len(row['summary'])>remaining:
                    break
                result.append(dict(row))
                remaining-=len(row['summary'])
            return result

    def upload(self, name, content):
        if self.root.is_relative_to(Path(__file__).resolve().parents[1]):
            raise ValueError('Configure the database on a persistent volume outside the checkout before uploading private cards')
        name = (name or '').replace('\\', '/').rsplit('/', 1)[-1]
        suffix = Path(name).suffix.lower()
        if suffix not in {'.xlsx', '.pdf', '.txt'}:
            raise ValueError('Upload xlsx, pdf or txt only')
        if not content or len(content) > MAX_BYTES:
            raise ValueError('Rate card must contain 1 byte to 10 MiB')
        if suffix == '.xlsx':
            from openpyxl import load_workbook
            from zipfile import ZipFile
            with ZipFile(io.BytesIO(content)) as z:
                if sum(i.file_size for i in z.infolist()) > 50 * 1024 * 1024:
                    raise ValueError('Expanded workbook too large')
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            lines = []
            used = 0
            try:
                for sheet in book:
                    lines.append('Sheet: ' + sheet.title)
                    for row in sheet.iter_rows(max_row=2000, max_col=40, values_only=True):
                        if any(v is not None for v in row):
                            line = json.dumps(list(row), ensure_ascii=False, default=str)
                            lines.append(line)
                            used += len(line)
                        if used >= MAX_CHARS:
                            break
                    if used >= MAX_CHARS:
                        break
            finally:
                book.close()
            summary = '\n'.join(lines)
        elif suffix == '.pdf':
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(content))
            summary = '\n'.join(p.extract_text() or '' for p in reader.pages[:30])
        else:
            summary = content.decode('utf-8-sig')
        if not summary.strip():
            raise ValueError('No readable text; upload a text-based card')
        summary = summary[:MAX_CHARS]
        ident = uuid4().hex
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / (ident + suffix)
        target.write_bytes(content)
        try:
            with connection_scope(self.db_path) as c:
                # Re-uploading a named card replaces its prompt summary.
                c.execute('DELETE FROM closer_ratecards WHERE name=?', (name,))
                c.execute('INSERT INTO closer_ratecards VALUES (?,?,?,?,?)',
                          (ident, name, len(content), datetime.now(timezone.utc).isoformat(), summary))
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return next(r for r in self.list() if r['id'] == ident)
