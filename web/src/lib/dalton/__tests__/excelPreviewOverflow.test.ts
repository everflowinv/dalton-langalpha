import { describe, expect, it } from 'vitest';
import type { GridCell, SheetColumn } from '@/pages/ChatAgent/components/viewers/excel/parse';
import {
  computeCellOverflow,
  EXCEL_CELL_HORIZONTAL_PADDING_PX,
} from '../excelPreviewOverflow';

const empty = (overrides: Partial<GridCell> = {}): GridCell => ({
  text: '',
  calculated: true,
  kind: 'empty',
  isText: false,
  style: {},
  ...overrides,
});

const textCell = (text: string, overrides: Partial<GridCell> = {}): GridCell => ({
  text,
  calculated: true,
  kind: 'value',
  isText: true,
  style: {},
  ...overrides,
});

const numCell = (text: string, overrides: Partial<GridCell> = {}): GridCell => ({
  text,
  calculated: true,
  kind: 'value',
  isText: false,
  style: {},
  ...overrides,
});

const col = (widthPx: number, hidden = false): SheetColumn => ({
  widthPx,
  hidden,
  hasCustomWidth: true,
});

describe('computeCellOverflow', () => {
  it('extends a default left-aligned text cell across contiguous empty cells and sums their widths', () => {
    const cells = [textCell('Long Revenue Breakdown'), empty(), empty(), numCell('100')];
    const cols = [col(50), col(70), col(80), col(60)];

    expect(computeCellOverflow(cells, 0, cells[0].text, cols, 64)).toEqual({
      spanCols: 3,
      widthPx: 200,
      maxContentWidthPx: 200 - EXCEL_CELL_HORIZONTAL_PADDING_PX,
    });
  });

  it('returns null when the next cell has content or when at the right edge', () => {
    const cells = [textCell('Blocked'), numCell('42'), textCell('Last col')];
    const cols = [col(50), col(60), col(70)];

    expect(computeCellOverflow(cells, 0, cells[0].text, cols, 64)).toBeNull();
    expect(computeCellOverflow(cells, 2, cells[2].text, cols, 64)).toBeNull();
  });

  it('does not overflow numbers, dates, errors, or uncalculated formulas', () => {
    const numRow = [numCell('1,234,567'), empty()];
    const leftNumRow = [numCell('1,234,567', { style: { textAlign: 'left' } }), empty()];
    const errRow = [numCell('#REF!', { error: '#REF!' }), empty()];
    const uncalcRow = [
      {
        text: '=SUM(A1:A10)',
        formula: 'SUM(A1:A10)',
        calculated: false,
        kind: 'formula' as const,
        isText: true,
        style: {},
      },
      empty(),
    ];
    const cols = [col(50), col(60)];

    expect(computeCellOverflow(numRow, 0, numRow[0].text, cols, 64)).toBeNull();
    expect(computeCellOverflow(leftNumRow, 0, leftNumRow[0].text, cols, 64)).toBeNull();
    expect(computeCellOverflow(errRow, 0, errRow[0].text, cols, 64)).toBeNull();
    expect(computeCellOverflow(uncalcRow, 0, uncalcRow[0].text, cols, 64)).toBeNull();
  });

  it('respects alignment and wrapText restrictions', () => {
    const cols = [col(50), col(60)];
    const explicitLeft = [textCell('Left', { style: { textAlign: 'left' } }), empty()];
    const rightAligned = [textCell('Right', { style: { textAlign: 'right' } }), empty()];
    const centered = [textCell('Center', { style: { textAlign: 'center' } }), empty()];
    const wrapped = [textCell('Wrapped', { style: { whiteSpace: 'pre-wrap' } }), empty()];

    expect(computeCellOverflow(explicitLeft, 0, 'Left', cols, 64)).toEqual({
      spanCols: 2,
      widthPx: 110,
      maxContentWidthPx: 102,
    });
    expect(computeCellOverflow(rightAligned, 0, 'Right', cols, 64)).toBeNull();
    expect(computeCellOverflow(centered, 0, 'Center', cols, 64)).toBeNull();
    expect(computeCellOverflow(wrapped, 0, 'Wrapped', cols, 64)).toBeNull();
  });

  it('leaves merged source cells unchanged and stops before merged neighbors', () => {
    const cols = [col(50), col(60), col(70)];
    const mergedSource = [textCell('Merged', { colSpan: 2 }), empty({ master: { row: 1, col: 1 } }), empty()];
    const verticalMergeSource = [textCell('Tall', { rowSpan: 2 }), empty(), empty()];
    const mergedNeighbor = [textCell('Label'), empty({ colSpan: 2 }), empty({ master: { row: 1, col: 2 } })];
    const coveredNeighbor = [textCell('Label'), empty({ master: { row: 1, col: 2 } }), empty()];

    expect(computeCellOverflow(mergedSource, 0, 'Merged', cols, 64)).toBeNull();
    expect(computeCellOverflow(verticalMergeSource, 0, 'Tall', cols, 64)).toBeNull();
    expect(computeCellOverflow(mergedNeighbor, 0, 'Label', cols, 64)).toBeNull();
    expect(computeCellOverflow(coveredNeighbor, 0, 'Label', cols, 64)).toBeNull();
  });

  it('skips hidden columns and stops at the first visible non-empty cell after hidden columns', () => {
    // Col 0 visible (50), Col 1 hidden (90, even if non-empty), Col 2 visible empty (70), Col 3 visible non-empty (60)
    const cells = [textCell('Title'), textCell('Hidden'), empty(), numCell('99')];
    const cols = [col(50), col(90, true), col(70), col(60)];

    expect(computeCellOverflow(cells, 0, 'Title', cols, 64)).toEqual({
      spanCols: 2,
      widthPx: 120,
      maxContentWidthPx: 112,
    });

    // When the first visible cell after a hidden column is non-empty, stop immediately (no overflow)
    const blockedAfterHidden = [textCell('Title'), empty(), numCell('99')];
    const cols2 = [col(50), col(90, true), col(60)];
    expect(computeCellOverflow(blockedAfterHidden, 0, 'Title', cols2, 64)).toBeNull();
  });

  it('stops at a formula returning empty string and allows string-result formulas to overflow', () => {
    const cols = [col(50), col(60), col(70)];
    const emptyFormula: GridCell = {
      text: '',
      formula: '""',
      calculated: true,
      kind: 'formula',
      isText: true,
      style: {},
    };
    const stringFormula: GridCell = {
      text: 'Long computed label',
      formula: 'A2&" label"',
      calculated: true,
      kind: 'formula',
      isText: true,
      style: {},
    };

    expect(computeCellOverflow([textCell('Label'), emptyFormula, empty()], 0, 'Label', cols, 64)).toBeNull();
    expect(computeCellOverflow([stringFormula, empty(), empty()], 0, stringFormula.text, cols, 64)).toEqual({
      spanCols: 3,
      widthPx: 180,
      maxContentWidthPx: 172,
    });
  });

  it('falls back to defaultColWidthPx when column metadata is omitted', () => {
    const cells = [textCell('Note'), empty()];
    expect(computeCellOverflow(cells, 0, 'Note', undefined, 64)).toEqual({
      spanCols: 2,
      widthPx: 128,
      maxContentWidthPx: 120,
    });
  });
});
