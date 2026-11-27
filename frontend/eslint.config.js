import js from '@eslint/js';
import ts from 'typescript-eslint';
import globals from 'globals';
import hooks from 'eslint-plugin-react-hooks';

export default ts.config(
  {ignores: ['dist/**', 'playwright-report/**', 'test-results/**', 'src/api/schema.ts']},
  js.configs.recommended, ...ts.configs.recommended,
  {languageOptions: {globals: {...globals.browser, ...globals.node}},
    plugins: {'react-hooks': hooks}, rules: {
      ...hooks.configs.recommended.rules,
      'react-hooks/set-state-in-effect': 'off',
      'react-hooks/preserve-manual-memoization': 'off',
    }},
);
