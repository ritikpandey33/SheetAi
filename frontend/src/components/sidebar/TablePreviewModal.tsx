/**
 * TablePreviewModal.tsx — Shows detected tables from a parsed PDF.
 * User selects which tables to import as separate sheet tabs.
 * Appears after a PDF is parsed and tables are detected (status: "tables_ready").
 */
import { useState } from 'react';
import { FileSpreadsheet, Check, X, AlertTriangle, Layers } from 'lucide-react';
import type { TablePreview } from '../../stores/projectStore';
import api from '../../services/api';

interface TablePreviewModalProps {
  fileId: string;
  fileName: string;
  tables: TablePreview[];
  onClose: () => void;
  onSheetsCreated: (sheetId: string, projectId?: string) => void;
}

export const TablePreviewModal = ({
  fileId,
  fileName,
  tables,
  onClose,
  onSheetsCreated,
}: TablePreviewModalProps) => {
  const [selectedIndices, setSelectedIndices] = useState<Set<number>>(
    new Set(tables.map((t) => t.index))
  );
  const [isCreating, setIsCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const toggleTable = (index: number) => {
    setSelectedIndices((prev) => {
      const next = new Set(prev);
      if (next.has(index)) {
        next.delete(index);
      } else {
        next.add(index);
      }
      return next;
    });
  };

  const selectAll = () => {
    setSelectedIndices(new Set(tables.map((t) => t.index)));
  };

  const deselectAll = () => {
    setSelectedIndices(new Set());
  };

  const handleCreate = async () => {
    if (selectedIndices.size === 0) return;
    setIsCreating(true);
    setError(null);

    try {
      const response = await api.post(`/api/files/${fileId}/create-sheets`, {
        selected_indices: Array.from(selectedIndices),
      });
      onSheetsCreated(response.data.sheet_id, response.data.project_id);
    } catch (err: any) {
      setError(err.response?.data?.detail || 'Failed to create sheets');
    } finally {
      setIsCreating(false);
    }
  };

  return (
    <div style={styles.overlay} onClick={onClose}>
      <div style={styles.modal} onClick={(e) => e.stopPropagation()}>
        {/* Header */}
        <div style={styles.header}>
          <div style={styles.headerLeft}>
            <Layers size={18} style={{ color: '#3A7D44' }} />
            <div>
              <h2 style={styles.title}>Tables Detected</h2>
              <p style={styles.subtitle}>
                Found {tables.length} table{tables.length !== 1 ? 's' : ''} in{' '}
                <strong>{fileName}</strong>
              </p>
            </div>
          </div>
          <button onClick={onClose} style={styles.closeBtn}>
            <X size={18} />
          </button>
        </div>

        {/* Warning if > 20 */}
        {tables.length >= 20 && (
          <div style={styles.warning}>
            <AlertTriangle size={14} />
            <span>Showing first 20 tables. Large PDFs may have more.</span>
          </div>
        )}

        {/* Selection Controls */}
        <div style={styles.controls}>
          <span style={styles.controlText}>
            {selectedIndices.size} of {tables.length} selected
          </span>
          <div style={styles.controlButtons}>
            <button onClick={selectAll} style={styles.controlBtn}>
              Select all
            </button>
            <button onClick={deselectAll} style={styles.controlBtn}>
              Deselect all
            </button>
          </div>
        </div>

        {/* Table List */}
        <div style={styles.tableList}>
          {tables.map((table) => {
            const isSelected = selectedIndices.has(table.index);
            return (
              <div
                key={table.index}
                style={{
                  ...styles.tableCard,
                  ...(isSelected ? styles.tableCardSelected : {}),
                }}
                onClick={() => toggleTable(table.index)}
              >
                <div style={styles.tableCardHeader}>
                  <div style={styles.checkbox}>
                    {isSelected && <Check size={12} />}
                  </div>
                  <FileSpreadsheet
                    size={15}
                    style={{ color: isSelected ? '#3A7D44' : '#999' }}
                  />
                  <span style={styles.tableName}>{table.name}</span>
                  <span style={styles.tableMeta}>
                    {table.row_count} rows · {table.col_count} cols
                  </span>
                </div>

                {/* Preview: show headers */}
                <div style={styles.previewRow}>
                  {table.headers.slice(0, 6).map((h, i) => (
                    <span key={i} style={styles.headerChip}>
                      {h}
                    </span>
                  ))}
                  {table.headers.length > 6 && (
                    <span style={styles.moreChip}>+{table.headers.length - 6}</span>
                  )}
                </div>

                {/* Preview: first 2 data rows */}
                {table.preview_rows.slice(0, 2).map((row, ri) => (
                  <div key={ri} style={styles.previewDataRow}>
                    {row.slice(0, 6).map((cell, ci) => (
                      <span key={ci} style={styles.dataCell}>
                        {cell || '—'}
                      </span>
                    ))}
                  </div>
                ))}
              </div>
            );
          })}
        </div>

        {/* Error */}
        {error && <div style={styles.error}>{error}</div>}

        {/* Footer */}
        <div style={styles.footer}>
          <button onClick={onClose} style={styles.cancelBtn}>
            Cancel
          </button>
          <button
            onClick={handleCreate}
            disabled={selectedIndices.size === 0 || isCreating}
            style={{
              ...styles.createBtn,
              ...(selectedIndices.size === 0 ? styles.createBtnDisabled : {}),
            }}
          >
            {isCreating
              ? 'Creating...'
              : `Import ${selectedIndices.size} table${selectedIndices.size !== 1 ? 's' : ''}`}
          </button>
        </div>
      </div>
    </div>
  );
};

// ── Styles ──────────────────────────────────────────────────────────────

const styles: Record<string, React.CSSProperties> = {
  overlay: {
    position: 'fixed',
    inset: 0,
    background: 'rgba(0,0,0,0.4)',
    backdropFilter: 'blur(4px)',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    zIndex: 1000,
  },
  modal: {
    background: '#FFFFFF',
    borderRadius: 12,
    width: 560,
    maxHeight: '80vh',
    display: 'flex',
    flexDirection: 'column',
    boxShadow: '0 20px 60px rgba(0,0,0,0.2)',
  },
  header: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    padding: '16px 20px',
    borderBottom: '1px solid #EEEBE4',
  },
  headerLeft: {
    display: 'flex',
    alignItems: 'center',
    gap: 10,
  },
  title: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 15,
    fontWeight: 600,
    color: '#1C1C1A',
    margin: 0,
  },
  subtitle: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    color: '#888',
    margin: 0,
  },
  closeBtn: {
    background: 'none',
    border: 'none',
    cursor: 'pointer',
    color: '#999',
    padding: 4,
  },
  warning: {
    display: 'flex',
    alignItems: 'center',
    gap: 6,
    padding: '8px 20px',
    background: '#FFF8E1',
    color: '#B8860B',
    fontSize: 12,
    fontFamily: "'DM Sans', sans-serif",
  },
  controls: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    padding: '8px 20px',
    borderBottom: '1px solid #F5F5F0',
  },
  controlText: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    color: '#888',
  },
  controlButtons: {
    display: 'flex',
    gap: 8,
  },
  controlBtn: {
    background: 'none',
    border: 'none',
    cursor: 'pointer',
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    color: '#3A7D44',
    fontWeight: 500,
  },
  tableList: {
    flex: 1,
    overflowY: 'auto',
    padding: '8px 16px',
    display: 'flex',
    flexDirection: 'column',
    gap: 8,
  },
  tableCard: {
    border: '1px solid #EEEBE4',
    borderRadius: 8,
    padding: '10px 12px',
    cursor: 'pointer',
    transition: 'border-color 0.15s, background 0.15s',
  },
  tableCardSelected: {
    borderColor: '#3A7D44',
    background: '#F5FAF5',
  },
  tableCardHeader: {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    marginBottom: 6,
  },
  checkbox: {
    width: 16,
    height: 16,
    borderRadius: 4,
    border: '1.5px solid #CCC',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    flexShrink: 0,
    background: '#FFF',
    color: '#3A7D44',
  },
  tableName: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 13,
    fontWeight: 500,
    color: '#1C1C1A',
    flex: 1,
  },
  tableMeta: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 11,
    color: '#AAA',
    flexShrink: 0,
  },
  previewRow: {
    display: 'flex',
    gap: 4,
    flexWrap: 'wrap' as const,
    marginBottom: 4,
  },
  headerChip: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    fontWeight: 500,
    color: '#3A7D44',
    background: '#E8F5E9',
    padding: '2px 6px',
    borderRadius: 4,
  },
  moreChip: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    color: '#999',
    padding: '2px 4px',
  },
  previewDataRow: {
    display: 'flex',
    gap: 4,
    flexWrap: 'wrap' as const,
  },
  dataCell: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    color: '#777',
    background: '#F9F9F6',
    padding: '1px 5px',
    borderRadius: 3,
    maxWidth: 80,
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap' as const,
  },
  error: {
    padding: '8px 20px',
    background: '#FFF0F0',
    color: '#D32F2F',
    fontSize: 12,
    fontFamily: "'DM Sans', sans-serif",
  },
  footer: {
    display: 'flex',
    justifyContent: 'flex-end',
    gap: 8,
    padding: '12px 20px',
    borderTop: '1px solid #EEEBE4',
  },
  cancelBtn: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 13,
    padding: '6px 16px',
    borderRadius: 6,
    border: '1px solid #DDD',
    background: '#FFF',
    color: '#666',
    cursor: 'pointer',
  },
  createBtn: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 13,
    fontWeight: 500,
    padding: '6px 18px',
    borderRadius: 6,
    border: 'none',
    background: '#3A7D44',
    color: '#FFF',
    cursor: 'pointer',
  },
  createBtnDisabled: {
    opacity: 0.4,
    cursor: 'not-allowed',
  },
};
