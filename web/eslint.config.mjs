import nextCoreWebVitals from "eslint-config-next/core-web-vitals";
import nextTypescript from "eslint-config-next/typescript";

const eslintConfig = [
  ...nextCoreWebVitals,
  ...nextTypescript,
  {
    rules: {
      // enforcement/type-safety.md: no `any`, no unguarded non-null `!`.
      "@typescript-eslint/no-explicit-any": "error",
      "@typescript-eslint/no-non-null-assertion": "error",
    },
  },
  { ignores: [".next/**", "node_modules/**", "next-env.d.ts", "src/api/schema.d.ts"] },
];

export default eslintConfig;
