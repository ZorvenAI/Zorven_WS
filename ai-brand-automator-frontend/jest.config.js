// eslint-disable-next-line @typescript-eslint/no-require-imports
const nextJest = require('next/jest')

const createJestConfig = nextJest({
  // Provide the path to your Next.js app to load next.config.js and .env files in your test environment
  dir: './',
})

// Add any custom config to be passed to Jest
const customJestConfig = {
  setupFilesAfterEnv: ['<rootDir>/jest.setup.js'],
  testEnvironment: 'jest-environment-jsdom',
  moduleNameMapper: {
    '^@/(.*)$': '<rootDir>/src/$1',
  },
  testMatch: [
    '**/__tests__/**/*.[jt]s?(x)',
    '**/?(*.)+(spec|test).[jt]s?(x)',
  ],
  testPathIgnorePatterns: [
    '<rootDir>/node_modules/',
    '<rootDir>/e2e/',
  ],
  collectCoverageFrom: [
    'src/**/*.{js,jsx,ts,tsx}',
    '!src/**/*.d.ts',
    '!src/**/*.stories.{js,jsx,ts,tsx}',
  ],
  coverageThreshold: {
    global: {
      branches: 10,
      functions: 15,
      lines: 18,
      statements: 18,
    },
  },
}

// react-markdown and its unified/remark/micromark tree ship ESM only, which
// Jest's default pipeline leaves untransformed. jest.setup.js stands it in
// globally for that reason; a test that needs the real renderer (the OIA
// review card) calls jest.unmock('react-markdown') and relies on these
// packages being transformed here. `geist` is next/jest's own exception.
const ESM_PACKAGES = [
  'geist',
  '@ungap/structured-clone',
  'bail',
  'ccount',
  'character-entities[a-z0-9-]*',
  'character-reference-invalid',
  'comma-separated-tokens',
  'decode-named-character-reference',
  'devlop',
  'escape-string-regexp',
  'estree-util-[a-z-]+',
  'hast-util-[a-z-]+',
  'html-url-attributes',
  'is-[a-z-]+',
  'longest-streak',
  'markdown-table',
  'mdast-util-[a-z-]+',
  'micromark[a-z-]*',
  'parse-entities',
  'property-information',
  'react-markdown',
  'remark-[a-z-]+',
  'space-separated-tokens',
  'stringify-entities',
  'trim-lines',
  'trough',
  'unified',
  'unist-util-[a-z-]+',
  'vfile[a-z-]*',
  'zwitch',
]

// createJestConfig is exported this way to ensure that next/jest can load the Next.js config which is async
module.exports = async () => {
  const config = await createJestConfig(customJestConfig)()
  config.transformIgnorePatterns = [
    `/node_modules/(?!(${ESM_PACKAGES.join('|')})/)`,
    ...config.transformIgnorePatterns.filter(
      (p) => !p.includes('node_modules'),
    ),
  ]
  return config
}
