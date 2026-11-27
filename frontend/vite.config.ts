import {defineConfig} from 'vitest/config';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {port: 5173, strictPort: true,
    watch: {ignored: ['**/*.tsbuildinfo', '**/test-results/**', '**/playwright-report/**']}, proxy: {
    '/api': {target: 'http://127.0.0.1:8000'}, '/health': {target: 'http://127.0.0.1:8000'},
  }},
  test: {environment: 'jsdom', globals: true, setupFiles: './src/test/setup.ts',
    include: ['src/**/*.test.{ts,tsx}'], restoreMocks: true},
  build: {sourcemap: false},
});
