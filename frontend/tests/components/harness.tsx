import * as TooltipPrimitive from "@radix-ui/react-tooltip";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { vi } from "vitest";

export function renderWithClient(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrap = (node: React.ReactElement) => (
    <QueryClientProvider client={client}>
      <TooltipPrimitive.Provider>{node}</TooltipPrimitive.Provider>
    </QueryClientProvider>
  );
  const view = render(wrap(ui));
  return { client, ...view, rerender: (node: React.ReactElement) => view.rerender(wrap(node)) };
}

export interface Call {
  method: string;
  url: string;
  headers: Record<string, string>;
}

type Handler = (call: Call) => Response | Promise<Response>;

export function mockBff(handler: Handler) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, init: RequestInit = {}) => {
      const call = {
        method: init.method ?? "GET",
        url: input,
        headers: (init.headers ?? {}) as Record<string, string>,
      };
      calls.push(call);
      return handler(call);
    }),
  );
  return calls;
}

export const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
