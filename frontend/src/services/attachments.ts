import api from './api';
import { isSpreadsheetFile } from './spreadsheetImport';

export interface Attachment {
  id: string;
  table_name: string;
  filename: string;
  row_count: number;
  columns: string[];
}

/**
 * Attach a file to a sheet as a second, queryable table.
 *
 * Two routes, mirroring the sheet-upload split that already exists:
 *   CSV  → send the raw file; the server streams it into DuckDB.
 *   XLSX → parse here (SheetJS) and send the snapshot, because the server has
 *          no xlsx reader yet.
 *
 * Sending a 12 MB CSV as parsed JSON is what killed the old import path, so the
 * CSV branch deliberately never touches the file's contents in the browser.
 */
export const attachFile = async (sheetId: string, file: File): Promise<Attachment> => {
  if (!isSpreadsheetFile(file.name)) {
    throw new Error('Attach a .csv, .xlsx or .xls file');
  }
  // Raw file, one road for every type — the server picks the reader. Nothing
  // is parsed in the browser: sending a 6 MB workbook as JSON cost 14 s and a
  // 33 MB body, and the file itself is smaller than the JSON describing it.
  const form = new FormData();
  form.append('file', file);
  const res = await api.post(`/api/sheets/${sheetId}/attachments`, form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  });
  return res.data;
};

export const listAttachments = async (sheetId: string): Promise<Attachment[]> => {
  const res = await api.get(`/api/sheets/${sheetId}/attachments`);
  return res.data.attachments ?? [];
};

export const removeAttachment = async (sheetId: string, id: string): Promise<void> => {
  await api.delete(`/api/sheets/${sheetId}/attachments/${id}`);
};

/** Turn an axios failure into something worth showing a person. */
export const attachErrorMessage = (e: any): string => {
  const detail = e?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (e?.message) return String(e.message);
  return 'Could not attach that file';
};
