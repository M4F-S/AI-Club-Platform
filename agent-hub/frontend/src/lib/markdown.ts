import DOMPurify from 'dompurify';
import { Marked } from 'marked';

const markedInstance = new Marked({
  gfm: true,
  breaks: true,
});

const ALLOWED_TAGS: string[] = [
  'a',
  'b',
  'blockquote',
  'br',
  'code',
  'del',
  'div',
  'em',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'hr',
  'i',
  'img',
  'li',
  'ol',
  'p',
  'pre',
  's',
  'span',
  'strong',
  'table',
  'tbody',
  'td',
  'th',
  'thead',
  'tr',
  'u',
  'ul',
];

const FORBID_TAGS: string[] = [
  'script',
  'iframe',
  'object',
  'embed',
  'form',
  'style',
  'svg',
  'math',
];

const ALLOWED_ATTR: string[] = ['href', 'title', 'alt', 'src', 'class', 'target', 'rel'];

const FORBID_ATTR: string[] = [
  'onerror',
  'onload',
  'onclick',
  'style',
  'onmouseover',
  'onfocus',
  'srcdoc',
];

/**
 * Only allow https:, http:, mailto:, or explicit relative paths (/foo, #anchor, ./foo, ../foo).
 * Blocks javascript:, vbscript:, data:text/html, and arbitrary custom URI schemes.
 */
const ALLOWED_URI_REGEXP = /^(?:(?:https?|mailto):|\/(?!\/)|#|\.\.?\/)/i;

const DANGEROUS_SCHEME_RE = /^\s*(?:javascript|vbscript|data\s*:\s*text\/html)/i;

let hooksInstalled = false;

function getPurifier(): typeof DOMPurify {
  if (!hooksInstalled && typeof DOMPurify.addHook === 'function') {
    DOMPurify.addHook('afterSanitizeAttributes', (node: Element) => {
      for (const attr of ['href', 'src'] as const) {
        const val = node.getAttribute(attr);
        if (val !== null) {
          const compact = val.replace(/[\u0000-\u001f\u007f-\u009f\s]+/g, '');
          if (DANGEROUS_SCHEME_RE.test(compact) || !ALLOWED_URI_REGEXP.test(val.trim())) {
            node.removeAttribute(attr);
          }
        }
      }

      if (node.tagName === 'A') {
        const href = node.getAttribute('href');
        if (href && /^https?:\/\//i.test(href)) {
          node.setAttribute('target', '_blank');
          node.setAttribute('rel', 'noopener noreferrer');
        }
      }
    });
    hooksInstalled = true;
  }
  return DOMPurify;
}

/**
 * Convert untrusted agent Markdown into strictly sanitized HTML safe for `{@html ...}`.
 * Strips active tags (`<script>`, `<svg>`, `<iframe>`, `<form>`, `<style>`, etc.),
 * strips event handlers (`onerror`, `onload`, `onclick`, `style`), and neutralizes
 * `javascript:`, `vbscript:`, and `data:text/html` links while preserving escaped
 * code blocks inside `<code>`.
 */
export function renderSafeMarkdown(md: string): string {
  if (!md) return '';
  const rawHtml = markedInstance.parse(md, { async: false }) as string;
  const purifier = getPurifier();
  return purifier.sanitize(rawHtml, {
    ALLOWED_TAGS,
    FORBID_TAGS,
    ALLOWED_ATTR,
    FORBID_ATTR,
    ALLOW_DATA_ATTR: false,
    ALLOWED_URI_REGEXP,
    RETURN_TRUSTED_TYPE: false,
  });
}
