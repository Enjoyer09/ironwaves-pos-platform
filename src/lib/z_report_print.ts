import { sanitizeEscPosText } from './escpos_builder';
import { printDirectOrFallback, type PrintDirectResult } from './local_print_agent';

/** Print the saved report's actual text, including history, without Chrome kiosk printing. */
export function buildZReportEscPos(html: string, paperWidth: '58mm' | '80mm' = '80mm'): string | undefined {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  doc.querySelectorAll('script,style,head,svg,img,iframe,object,embed').forEach(node => node.remove());
  const normalize = (text: string) => sanitizeEscPosText(text)
    .replace(/₼/g, 'AZN').replace(/[–—−]/g, '-').replace(/[“”]/g, '"')
    .replace(/[‘’]/g, "'").replace(/…/g, '...').replace(/•/g, '*').replace(/\s+/g, ' ').trim();
  // Preserve Unicode reports via the HTML path rather than dropping non-Latin text.
  if (/[^\x20-\x7e]/.test(normalize(doc.body.textContent || ''))) return undefined;
  const columns = paperWidth === '58mm' ? 32 : 48;
  const lines: string[] = [];
  function wrap(text: string): string[] {
    const result: string[] = [];
    let remaining = normalize(text);
    while (remaining.length > columns) {
      const space = remaining.lastIndexOf(' ', columns);
      const end = space > 0 ? space : columns;
      result.push(remaining.slice(0, end));
      remaining = remaining.slice(end).trimStart();
    }
    if (remaining) result.push(remaining);
    return result;
  }
  function walk(node: Node) {
    if (node.nodeType === Node.TEXT_NODE) {
      lines.push(...wrap(node.textContent || ''));
      return;
    }
    if (!(node instanceof Element)) return;
    if (node.hasAttribute('hidden') || /display\s*:\s*none/i.test(node.getAttribute('style') || '')) return;
    if (node.tagName === 'HR') { lines.push('-'.repeat(columns)); return; }
    if (node.tagName === 'BR') { lines.push(''); return; }
    if (node.classList.contains('line') || node.tagName === 'TR') {
      const cells = Array.from(node.children);
      if (cells.length >= 2) {
        const left = normalize(cells.slice(0, -1).map(cell => cell.textContent || '').join(' '));
        const right = normalize(cells.at(-1)?.textContent || '');
        if (left.length + right.length + 1 <= columns) {
          lines.push(left.padEnd(columns - right.length, ' ') + right);
        } else {
          lines.push(...wrap(left));
          for (const part of wrap(right)) lines.push(part.padStart(columns, ' '));
        }
        return;
      }
    }
    const blockChildren = Array.from(node.children).some(child =>
      /^(DIV|P|H[1-6]|TABLE|THEAD|TBODY|TR|UL|OL|LI|HR|BR|SECTION|ARTICLE|MAIN)$/.test(child.tagName));
    if (!blockChildren) { lines.push(...wrap(node.textContent || '')); return; }
    node.childNodes.forEach(walk);
  }
  walk(doc.body);
  if (!lines.some(line => line.trim())) return undefined;
  return '\x1b@\x1bt\x00\x1b!\x00\x1ba\x00' + lines.join('\n') + '\n\x1bd\x05\x1dV\x01';
}

/** Read the same accepted job only; never replay a POST or switch print engines. */
export async function waitForZReportPrintJob(result: PrintDirectResult, timeoutMs = 12000): Promise<PrintDirectResult> {
  if (!result.success || result.method !== 'agent' || !result.pending || !result.jobId) return result;
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), Math.min(1500, deadline - Date.now()));
    try {
      const response: Response = await fetch(`http://127.0.0.1:17777/jobs/${encodeURIComponent(result.jobId)}`, { signal: controller.signal });
      if (!response.ok) break;
      const data: { job?: { job_id?: string; status?: string } } = await response.json();
      if (data?.job?.job_id !== result.jobId) break;
      if (data.job.status === 'submitted') return { ...result, pending: false };
      if (!['queued', 'processing'].includes(data.job.status || '')) {
        return { ...result, success: false, pending: false,
          error: 'Z-hesabat printerə göndərilə bilmədi. Printeri və Print Agent növbəsini yoxlayın. Avtomatik təkrar çap göndərilmədi.' };
      }
    } catch { break; }
    finally { window.clearTimeout(timer); }
    const delay = Math.min(300, deadline - Date.now());
    if (delay > 0) await new Promise(resolve => window.setTimeout(resolve, delay));
  }
  return result;
}

export async function printZReportReceipt(html: string, options: { printerName?: string; useQz?: boolean; paperWidth?: '58mm' | '80mm' }) {
  const rawCommands = buildZReportEscPos(html, options.paperWidth);
  const result = await printDirectOrFallback(html, { ...options, rawCommands, preferHtml: !rawCommands, allowBrowserFallback: true });
  return waitForZReportPrintJob(result);
}
