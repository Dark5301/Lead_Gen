import nextCoreWebVitals from "eslint-config-next/core-web-vitals";
import nextTypescript from "eslint-config-next/typescript";

const SERVER_MODULE = /(^|\/)lib\/server(\/|$)/;

/** A "use client" file may never reach into src/lib/server. */
const noServerInClient = {
  meta: {
    type: "problem",
    schema: [],
    messages: {
      banned: 'A "use client" file must not import from @/lib/server.',
    },
  },
  create(context) {
    const isClient = context.sourceCode.ast.body.some(
      (node) => node.type === "ExpressionStatement" && node.directive === "use client",
    );
    if (!isClient) return {};
    const check = (node) => {
      const source = node.source;
      if (source && typeof source.value === "string" && SERVER_MODULE.test(source.value)) {
        context.report({ node, messageId: "banned" });
      }
    };
    return {
      ImportDeclaration: check,
      ImportExpression: check,
      ExportNamedDeclaration: check,
      ExportAllDeclaration: check,
    };
  },
};

const PUBLIC_ENV_MESSAGE = "NEXT_PUBLIC_* variables are banned: nothing is exposed to the browser.";

const config = [
  {
    ignores: [".next/**", "node_modules/**", "coverage/**", "next-env.d.ts"],
  },
  ...nextCoreWebVitals,
  ...nextTypescript,
  {
    plugins: { leadgen: { rules: { "no-server-in-client": noServerInClient } } },
    rules: {
      "leadgen/no-server-in-client": "error",
      "react/no-danger": "error",
      "no-restricted-syntax": [
        "error",
        { selector: "Identifier[name=/^NEXT_PUBLIC_/]", message: PUBLIC_ENV_MESSAGE },
        { selector: "Literal[value=/NEXT_PUBLIC_/]", message: PUBLIC_ENV_MESSAGE },
        { selector: "TemplateElement[value.raw=/NEXT_PUBLIC_/]", message: PUBLIC_ENV_MESSAGE },
      ],
      "no-restricted-properties": [
        "error",
        {
          object: "process",
          property: "env",
          message: "Read the environment only in src/lib/server, src/proxy.ts or src/instrumentation.ts.",
        },
      ],
    },
  },
  {
    files: ["src/lib/server/**", "src/proxy.ts", "src/instrumentation.ts", "scripts/**"],
    rules: { "no-restricted-properties": "off" },
  },
  {
    // These two files name the banned prefix in order to detect it.
    files: ["eslint.config.mjs", "scripts/check-bundle-secrets.mjs"],
    rules: { "no-restricted-syntax": "off" },
  },
];

export default config;
