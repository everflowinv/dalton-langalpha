import type { GridCell, SheetColumn } from '@/pages/ChatAgent/components/viewers/excel/parse';

/** Horizontal padding (left + right) of `.excel-grid td` (`padding: 2px 4px`). */
export const EXCEL_CELL_HORIZONTAL_PADDING_PX = 8;

export interface CellOverflow {
  /** Number of visible columns covered, including the source cell itself (>= 2). */
  spanCols: number;
  /** Sum of actual pixel widths of all covered visible columns. */
  widthPx: number;
  /** Maximum content width (px) for the overflowing inner text box. */
  maxContentWidthPx: number;
}

function isLeftOrDefaultAlign(textAlign: GridCell['style']['textAlign']): boolean {
  if (!textAlign) return true;
  return textAlign === 'left' || textAlign === 'start' || (textAlign as string) === 'general';
}

function isWrapped(cell: GridCell): boolean {
  const ws = cell.style.whiteSpace;
  return Boolean(ws && ws !== 'nowrap');
}

function isMergedCell(cell: GridCell): boolean {
  return (
    cell.master != null ||
    (cell.colSpan != null && cell.colSpan > 1) ||
    (cell.rowSpan != null && cell.rowSpan > 1)
  );
}

function isEmptyUnmergedCell(cell: GridCell | undefined): boolean {
  if (!cell) return false;
  if (isMergedCell(cell)) return false;
  return cell.kind === 'empty' && cell.text === '' && !cell.formula && !cell.error;
}

/**
 * Compute Excel-like rightward text overflow across contiguous empty cells on the same row.
 *
 * Returns `null` when the cell is ineligible (not a string/text value, wrapped, non-left aligned,
 * merged, empty, or hidden) or when there are no visible empty unmerged cells immediately to its right.
 */
export function computeCellOverflow(
  cells: readonly GridCell[],
  colIndex: number,
  displayText: string,
  columns: readonly SheetColumn[] | undefined,
  defaultColWidthPx: number,
): CellOverflow | null {
  if (!displayText) return null;
  if (columns?.[colIndex]?.hidden) return null;

  const cell = cells[colIndex];
  if (!cell) return null;
  if (cell.kind === 'empty' || !cell.isText || !cell.calculated || cell.error) return null;
  if (isMergedCell(cell)) return null;
  if (isWrapped(cell)) return null;
  if (!isLeftOrDefaultAlign(cell.style.textAlign)) return null;

  const widthOf = (idx: number): number => columns?.[idx]?.widthPx ?? defaultColWidthPx;
  let spanCols = 1;
  let widthPx = widthOf(colIndex);

  for (let k = colIndex + 1; k < cells.length; k++) {
    if (columns?.[k]?.hidden) continue;
    if (!isEmptyUnmergedCell(cells[k])) break;
    spanCols++;
    widthPx += widthOf(k);
  }

  if (spanCols <= 1) return null;

  return {
    spanCols,
    widthPx,
    maxContentWidthPx: Math.max(0, widthPx - EXCEL_CELL_HORIZONTAL_PADDING_PX),
  };
}
