import '@testing-library/jest-dom/vitest';
import {afterEach, vi} from 'vitest';
import {cleanup} from '@testing-library/react';

Object.defineProperty(window, 'matchMedia', {writable: true, value: vi.fn().mockImplementation((query: string) => ({matches: false, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn()}))});
class ResizeObserverMock {observe() {} unobserve() {} disconnect() {}}
globalThis.ResizeObserver = ResizeObserverMock;
afterEach(() => {cleanup(); localStorage.clear(); vi.unstubAllGlobals();});
