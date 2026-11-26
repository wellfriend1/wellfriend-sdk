package wellfriend

import (
	"context"
	"iter"
)

// Pager walks the items of a list endpoint, fetching further pages only when
// they are needed. Use All with a range loop:
//
//	for doc, err := range wf.Documents.List(ctx, nil).All() {
//		if err != nil {
//			return err
//		}
//		fmt.Println(doc.ID)
//	}
//
// or Next, Current and Err:
//
//	pager := wf.Documents.List(ctx, nil)
//	for pager.Next() {
//		fmt.Println(pager.Current().ID)
//	}
//	if err := pager.Err(); err != nil { ... }
//
// A Pager is not safe for concurrent use.
type Pager[T any] struct {
	ctx     context.Context
	fetch   func(ctx context.Context, cursor *string) ([]T, *string, error)
	items   []T
	index   int
	cursor  *string
	started bool
	done    bool
	err     error
}

func newPager[T any](ctx context.Context, fetch func(ctx context.Context, cursor *string) ([]T, *string, error)) *Pager[T] {
	return &Pager[T]{ctx: ctx, fetch: fetch, index: -1}
}

// Next advances to the next item, fetching the next page when the current
// one is used up. It returns false at the end of the list or on an error.
func (p *Pager[T]) Next() bool {
	if p.err != nil {
		return false
	}
	p.index++
	for p.index >= len(p.items) {
		if p.done {
			return false
		}
		if !p.NextPage() {
			return false
		}
	}
	return true
}

// NextPage fetches the next page, which Page then returns. It returns false
// at the end of the list or on an error.
func (p *Pager[T]) NextPage() bool {
	if p.err != nil || p.done {
		return false
	}
	if p.started && p.cursor == nil {
		p.done = true
		return false
	}
	items, next, err := p.fetch(p.ctx, p.cursor)
	p.started = true
	if err != nil {
		p.err = err
		return false
	}
	p.items, p.index = items, 0
	if next == nil || *next == "" {
		p.cursor, p.done = nil, true
	} else {
		cursor := *next
		p.cursor = &cursor
	}
	return true
}

// Current returns the item Next moved to.
func (p *Pager[T]) Current() *T {
	if p.index < 0 || p.index >= len(p.items) {
		return nil
	}
	return &p.items[p.index]
}

// Page returns the items of the page fetched last.
func (p *Pager[T]) Page() []T { return p.items }

// Cursor returns the cursor of the next page, or "" on the last page. Pass
// it as a list call's Cursor parameter to continue later.
func (p *Pager[T]) Cursor() string {
	if p.cursor == nil {
		return ""
	}
	return *p.cursor
}

// Err returns the error that stopped the pager, if any.
func (p *Pager[T]) Err() error { return p.err }

// All returns an iterator over every remaining item. An error ends the
// iteration after it is yielded.
func (p *Pager[T]) All() iter.Seq2[*T, error] {
	return func(yield func(*T, error) bool) {
		for p.Next() {
			if !yield(p.Current(), nil) {
				return
			}
		}
		if p.err != nil {
			yield(nil, p.err)
		}
	}
}

// Collect reads every remaining item into a slice.
func (p *Pager[T]) Collect() ([]T, error) {
	var out []T
	for p.Next() {
		out = append(out, *p.Current())
	}
	return out, p.err
}
