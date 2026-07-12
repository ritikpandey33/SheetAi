/**
 * MarkdownMessage.tsx — renders assistant markdown (headings, bold, lists,
 * GFM tables) styled to the SheetAI design system.
 *
 * The analytics insight prompt instructs the model to answer with headers,
 * bold text, bullet lists, and markdown tables — without this component the
 * chat shows raw `##` / `**` / `-` symbols.
 */
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

export const MarkdownMessage = ({ content }: { content: string }) => (
  <div className="text-[13px] leading-relaxed text-text-primary [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      components={{
        h1: ({ children }) => <h1 className="text-[15px] font-semibold mt-4 mb-1.5">{children}</h1>,
        h2: ({ children }) => <h2 className="text-[14px] font-semibold mt-4 mb-1.5">{children}</h2>,
        h3: ({ children }) => <h3 className="text-[13px] font-semibold mt-3 mb-1">{children}</h3>,
        h4: ({ children }) => <h4 className="text-[13px] font-semibold mt-2.5 mb-1">{children}</h4>,
        p: ({ children }) => <p className="my-1.5">{children}</p>,
        ul: ({ children }) => <ul className="list-disc pl-5 my-1.5 space-y-0.5">{children}</ul>,
        ol: ({ children }) => <ol className="list-decimal pl-5 my-1.5 space-y-0.5">{children}</ol>,
        strong: ({ children }) => <strong className="font-semibold">{children}</strong>,
        a: ({ href, children }) => (
          <a href={href} target="_blank" rel="noreferrer" className="text-accent-green underline">
            {children}
          </a>
        ),
        code: ({ children }) => (
          <code className="bg-hover px-1 py-0.5 rounded text-[12px]">{children}</code>
        ),
        pre: ({ children }) => (
          <pre className="bg-hover p-2.5 rounded-lg overflow-x-auto text-[12px] my-2">{children}</pre>
        ),
        table: ({ children }) => (
          <div className="overflow-x-auto my-2 border border-border rounded-lg">
            <table className="w-full text-[12px] border-collapse">{children}</table>
          </div>
        ),
        thead: ({ children }) => <thead className="bg-primary">{children}</thead>,
        th: ({ children }) => (
          <th className="text-left px-3 py-1.5 font-semibold border-b border-border whitespace-nowrap">
            {children}
          </th>
        ),
        td: ({ children }) => <td className="px-3 py-1.5 border-b border-border/50">{children}</td>,
        hr: () => <hr className="border-border my-3" />,
        blockquote: ({ children }) => (
          <blockquote className="border-l-2 border-border pl-3 my-2 text-text-secondary">
            {children}
          </blockquote>
        ),
      }}
    >
      {content}
    </ReactMarkdown>
  </div>
);
