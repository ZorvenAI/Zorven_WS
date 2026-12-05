'use client';

/**
 * Renders a provenance value the way a reviewer reads it: text as markdown
 * (AI generation writes lists and bold), structured JSON as a sentence, a
 * list, or label/value lines. Shapes come from `describeValue`.
 *
 * react-markdown does not render raw HTML unless rehype-raw is added, so a
 * value containing `<script>` or `<img onerror>` shows as text.
 */

import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';

import { describeValue } from '@/lib/provenance-format';

const MARKDOWN_COMPONENTS: Components = {
  h1: ({ children }) => (
    <p className="mb-1 mt-2 font-semibold text-white first:mt-0">{children}</p>
  ),
  h2: ({ children }) => (
    <p className="mb-1 mt-2 font-semibold text-white first:mt-0">{children}</p>
  ),
  h3: ({ children }) => (
    <p className="mb-1 mt-2 font-medium text-white first:mt-0">{children}</p>
  ),
  p: ({ children }) => <p className="mb-2 last:mb-0">{children}</p>,
  ul: ({ children }) => (
    <ul className="mb-2 ml-5 list-outside list-disc space-y-1 last:mb-0">
      {children}
    </ul>
  ),
  ol: ({ children }) => (
    <ol className="mb-2 ml-5 list-outside list-decimal space-y-1 last:mb-0">
      {children}
    </ol>
  ),
  strong: ({ children }) => (
    <strong className="font-semibold text-white">{children}</strong>
  ),
  em: ({ children }) => <em className="italic">{children}</em>,
  a: ({ href, children }) => (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="text-brand-electric hover:underline"
    >
      {children}
    </a>
  ),
  code: ({ children }) => (
    <code className="rounded bg-white/10 px-1 font-mono text-xs">{children}</code>
  ),
  blockquote: ({ children }) => (
    <blockquote className="my-2 border-l-2 border-white/20 pl-3 italic">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-2 border-white/10" />,
};

export function ReviewMarkdown({ text }: { text: string }) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={MARKDOWN_COMPONENTS}>
      {text}
    </ReactMarkdown>
  );
}

interface ProvenanceValueProps {
  field: string;
  value: unknown;
}

export default function ProvenanceValue({ field, value }: ProvenanceValueProps) {
  const described = describeValue(field, value);
  const base = 'mb-3 text-sm text-brand-silver';

  switch (described.kind) {
    case 'empty':
      return <p className={base}>—</p>;
    case 'text':
      return (
        <div className={`${base} leading-relaxed`} data-testid="provenance-value">
          <ReviewMarkdown text={described.text} />
        </div>
      );
    case 'budget':
      return (
        <p className={`${base} font-medium text-white`} data-testid="provenance-value">
          {described.text}
        </p>
      );
    case 'items':
      return (
        <ul
          className={`${base} ml-5 list-outside list-disc space-y-1`}
          data-testid="provenance-value"
        >
          {described.items.map((item, i) => (
            <li key={i}>
              {item.label && (
                <span className="font-medium text-white">{item.label}: </span>
              )}
              {item.text}
            </li>
          ))}
        </ul>
      );
    case 'pairs':
      return (
        <dl
          className={`${base} grid grid-cols-[auto_1fr] gap-x-3 gap-y-1`}
          data-testid="provenance-value"
        >
          {described.pairs.map(([label, text]) => (
            <div key={label} className="contents">
              <dt className="font-medium text-white">{label}</dt>
              <dd className="break-words">{text}</dd>
            </div>
          ))}
        </dl>
      );
    case 'json':
      return (
        <pre
          className={`${base} overflow-x-auto whitespace-pre-wrap font-mono text-xs`}
          data-testid="provenance-value"
        >
          {described.text}
        </pre>
      );
  }
}
