import { describe, expect, it } from 'vitest';
import '@testing-library/jest-dom';
import { render, screen } from '@testing-library/react';
import { DaltonKeyValueGrid } from '../DaltonKeyValueList';

describe('DaltonKeyValueGrid', () => {
  it('draws no divider above grid cells after the first', () => {
    render(
      <DaltonKeyValueGrid
        columns={2}
        items={[
          { testId: 'cell-a', label: 'A', value: '1' },
          { testId: 'cell-b', label: 'B', value: '2' },
        ]}
      />,
    );
    // The settings-card rule draws a top border on every child after the first; cells opt out.
    expect(screen.getByTestId('cell-b')).toHaveStyle('border-top-style: none');
    expect(screen.getByTestId('cell-a')).toHaveStyle('border-top-style: none');
  });
});
