/** One page of a list. Iterate it with `for await` to walk every following page too. */
export class Page<T> implements AsyncIterable<T> {
  /** The items of this page. */
  readonly items: T[];
  /** The cursor of the next page, or null on the last page. */
  readonly nextCursor: string | null;
  /** The whole response body. */
  readonly body: Record<string, unknown>;
  private readonly fetchPage: (cursor?: string) => Promise<Page<T>>;

  constructor(items: T[], nextCursor: string | null, body: Record<string, unknown>, fetchPage: (cursor?: string) => Promise<Page<T>>) {
    this.items = items;
    this.nextCursor = nextCursor;
    this.body = body;
    this.fetchPage = fetchPage;
  }

  hasNextPage(): boolean {
    return this.nextCursor !== null;
  }

  async getNextPage(): Promise<Page<T>> {
    if (this.nextCursor === null) throw new Error("This is the last page.");
    return this.fetchPage(this.nextCursor);
  }

  async *[Symbol.asyncIterator](): AsyncIterator<T> {
    let page: Page<T> = this;
    for (;;) {
      yield* page.items;
      if (!page.hasNextPage()) return;
      page = await page.getNextPage();
    }
  }
}

/**
 * What every list method returns: `await` it for the first page, or iterate it with
 * `for await (const item of wf.documents.list())` to walk every item of every page.
 */
export class PagePromise<T> implements PromiseLike<Page<T>>, AsyncIterable<T> {
  private promise: Promise<Page<T>> | undefined;
  private readonly first: () => Promise<Page<T>>;

  constructor(first: () => Promise<Page<T>>) {
    this.first = first;
  }

  private load(): Promise<Page<T>> {
    this.promise ??= this.first();
    return this.promise;
  }

  then<A = Page<T>, B = never>(onfulfilled?: ((value: Page<T>) => A | PromiseLike<A>) | null, onrejected?: ((reason: unknown) => B | PromiseLike<B>) | null): Promise<A | B> {
    return this.load().then(onfulfilled, onrejected);
  }

  catch<B = never>(onrejected?: ((reason: unknown) => B | PromiseLike<B>) | null): Promise<Page<T> | B> {
    return this.load().catch(onrejected);
  }

  async *[Symbol.asyncIterator](): AsyncIterator<T> {
    yield* await this.load();
  }

  /** Collects every item of every page (up to `limit`). */
  async toArray(limit = Infinity): Promise<T[]> {
    const items: T[] = [];
    for await (const item of this) {
      if (items.length >= limit) break;
      items.push(item);
    }
    return items;
  }
}
