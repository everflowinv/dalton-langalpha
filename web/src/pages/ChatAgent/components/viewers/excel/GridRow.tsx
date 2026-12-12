import { memo, type Ref } from 'react';
import type { TFunction } from 'i18next';
import { columnName, type CellBox } from '@/pages/ChatAgent/utils/a1';
import { DEFAULT_COL_WIDTH_PX, withEquals, type GridCell, type SheetColumn } from './parse'; // DALTON-HOOK(excel-preview-widths)
// DALTON-HOOK(excel-preview-overflow): compute Excel-like rightward text overflow across empty cells
import { computeCellOverflow } from '@/lib/dalton/excelPreviewOverflow';

export interface GridRowProps {
  /** 1-based row number, as the sheet addresses it. */
  r: number;
  cells: GridCell[];
  // DALTON-HOOK(excel-preview-widths): column widths & hidden flags (stable reference on SheetData)
  columns?: readonly SheetColumn[];
  showFormulas: boolean;
  /**
   * The selection's columns where it crosses this row, 0/0 where it does not.
   * Numbers rather than a box so a row the selection never touched sees the
   * same props from one render to the next and bails out.
   */
  selLeft: number;
  selRight: number;
  /** Boxes of the active formula's precedents that reach this row. */
  precedents: readonly CellBox[];
  /** Column of the active cell when it sits on this row. */
  focusCol: number | null;
  /** The id the grid's `aria-activedescendant` points at. */
  focusId: string;
  focusRef: Ref<HTMLTableCellElement>;
  t: TFunction;
}

/**
 * One row of the spreadsheet grid. Kept free of hooks and of closures over
 * the viewer's state so `memo` can skip it: clicks are read off `data-r` /
 * `data-c` by one handler on the table.
 */
export function GridRowView({ r, cells, columns, showFormulas, selLeft, selRight, precedents, focusCol, focusId, focusRef, t }: GridRowProps) {
  return (
    <tr role="row">
      <th
        scope="row"
        role="rowheader"
        tabIndex={-1}
        data-r={r}
        className={`excel-row-num${selLeft > 0 ? ' is-active' : ''}`}
        title={t('excelViewer.selectRow', { n: r })}
      >
        {r}
      </th>
      {cells.map((cell, ci) => {
        const c = ci + 1;
        // DALTON-HOOK(excel-preview-widths): skip hidden columns and adjust merge colSpan for hidden interior columns
        if (columns?.[ci]?.hidden) return null;
        if (cell.master) {
          // If a horizontal merge's master column was hidden on this row, keep the table aligned
          // by letting the first visible column inside that merge span the remaining visible cells.
          const masterHidden = cell.master.row === r && columns?.[cell.master.col - 1]?.hidden === true;
          if (!masterHidden) return null;
          let hasEarlierVisible = false;
          for (let k = cell.master.col - 1; k < ci; k++) {
            if (!columns?.[k]?.hidden) {
              hasEarlierVisible = true;
              break;
            }
          }
          if (hasEarlierVisible) return null;
        }
        const effectiveCell = cell.master && cell.master.row === r ? (cells[cell.master.col - 1] ?? cell) : cell;
        const isFocus = focusCol === c;
        const selected = selLeft > 0 && c >= selLeft && c <= selRight;
        const classes: string[] = [];
        if (effectiveCell.isText) classes.push('is-text');
        if (effectiveCell.kind === 'formula') classes.push('is-formula');
        if (!effectiveCell.calculated) classes.push('is-uncalculated');
        if (effectiveCell.error) classes.push('is-error');
        if (precedents.length > 0 && precedents.some((b) => c >= b.left && c <= b.right)) classes.push('is-precedent');
        if (selected) classes.push('is-selected');
        if (isFocus) classes.push('is-focus');

        // DALTON-HOOK(excel-preview-widths): adjust merge colSpan for hidden columns and expose full text on hover
        let colSpan = effectiveCell.colSpan;
        if (colSpan && colSpan > 1 && columns) {
          const spanStart = cell.master && cell.master.row === r ? cell.master.col - 1 : ci;
          const spanEnd = Math.min(spanStart + colSpan, columns.length);
          let visibleSpan = 0;
          for (let k = spanStart; k < spanEnd; k++) {
            if (!columns[k]?.hidden) visibleSpan++;
          }
          colSpan = visibleSpan > 1 ? visibleSpan : undefined;
        }
        const displayText = showFormulas && effectiveCell.formula ? withEquals(effectiveCell.formula) : effectiveCell.text;
        const title = !effectiveCell.calculated
          ? t('excelViewer.noCachedValue')
          : (effectiveCell.hyperlink ?? (displayText || undefined));
        // DALTON-HOOK(excel-preview-overflow): extend eligible text cells across contiguous empty cells to the right
        const overflow = computeCellOverflow(cells, ci, displayText, columns, DEFAULT_COL_WIDTH_PX);
        if (overflow) classes.push('is-overflow');

        return (
          <td
            key={c}
            role="gridcell"
            id={isFocus ? focusId : undefined}
            ref={isFocus ? focusRef : undefined}
            className={classes.join(' ') || undefined}
            aria-selected={selected || undefined}
            data-r={r}
            data-c={c}
            data-ref={`${columnName(c)}${r}`}
            style={effectiveCell.style /* DALTON-HOOK(excel-preview-widths) */}
            colSpan={colSpan}
            rowSpan={effectiveCell.rowSpan}
            title={title}
          >
            {overflow ? (
              <span className="excel-cell-overflow" style={{ maxWidth: `${overflow.maxContentWidthPx}px` }}>
                {displayText}
              </span>
            ) : displayText}
          </td>
        );
      })}
    </tr>
  );
}

export const GridRow = memo(GridRowView);
