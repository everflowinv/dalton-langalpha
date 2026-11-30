import { afterEach, describe, expect, it } from 'vitest';
import '@testing-library/jest-dom';
import { render, screen } from '@testing-library/react';
import { DaltonKeyValueGrid } from '../DaltonKeyValueList';

// The real Settings.css divider rule: every child of a card after the first gets a top border.
const DIVIDER_RULE = '.settings-card > * + * { border-top: 1px solid rgb(200, 200, 200); }';

afterEach(() => {
  document.head.querySelectorAll('style[data-test-divider]').forEach((el) => el.remove());
});

describe('DaltonKeyValueGrid', () => {
  it('draws no divider above grid cells after the first', () => {
    const style = document.createElement('style');
    style.setAttribute('data-test-divider', '');
    style.textContent = DIVIDER_RULE;
    document.head.appendChild(style);
    render(
      <DaltonKeyValueGrid
        columns={2}
        items={[
          { testId: 'cell-a', label: 'A', value: '1' },
          { testId: 'cell-b', label: 'B', value: '2' },
        ]}
      />,
    );
    expect(getComputedStyle(screen.getByTestId('cell-b')).borderTopStyle).not.toBe('solid');
  });
});
