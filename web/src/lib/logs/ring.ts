// A list of fixed size: the newest items, the oldest dropped when it is full.
// The live log panel keeps its lines in one, so a tab left open for days
// holds as many lines as on its first minute.

export class RingBuffer<T> {
  readonly capacity: number;
  #items: (T | undefined)[];
  #start = 0;
  #size = 0;

  constructor(capacity: number) {
    if (!Number.isInteger(capacity) || capacity < 1) {
      throw new RangeError(`capacity must be a positive integer, not ${capacity}`);
    }
    this.capacity = capacity;
    this.#items = new Array<T | undefined>(capacity);
  }

  /** How many items it holds, at most `capacity`. */
  get size(): number {
    return this.#size;
  }

  /** Adds an item as the newest; the oldest goes when the buffer is full. */
  push(item: T): void {
    if (this.#size < this.capacity) {
      this.#items[(this.#start + this.#size) % this.capacity] = item;
      this.#size += 1;
      return;
    }
    this.#items[this.#start] = item;
    this.#start = (this.#start + 1) % this.capacity;
  }

  /** Empties the buffer. */
  clear(): void {
    this.#items = new Array<T | undefined>(this.capacity);
    this.#start = 0;
    this.#size = 0;
  }

  /** The items, oldest first, as a new array. */
  toArray(): T[] {
    const result: T[] = [];
    for (let i = 0; i < this.#size; i += 1) {
      result.push(this.#items[(this.#start + i) % this.capacity] as T);
    }
    return result;
  }
}
