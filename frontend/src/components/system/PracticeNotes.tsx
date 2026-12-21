import { useCallback, useEffect, useMemo, useState } from 'react'
import { practiceApi } from '../../api/practice'
import type { PracticeNote, PracticeNoteKind } from '../../types/practice'

const BADGE: Record<string, string> = {
  known: 'border-[#24503A] bg-[#0E1F16] text-[#7FD6A0]',
  to_try: 'border-[#2B4A5C] bg-[#0E1A22] text-[#7FB8D8]',
  yours: 'border-[#3A2E58] bg-[#1A1528] text-[#B9A2F0]',
}

const COPY: Record<PracticeNoteKind, { title: string; intro: string; placeholder: string; empty: string }> = {
  tool: {
    title: 'Her notes from using her tools',
    intro:
      'After her hands use your phone, she looks back at what she did and keeps notes per app. She reads them with the ' +
      'screen whenever that app is in front. Yours are never changed by her reviews.',
    placeholder: 'A note of yours, e.g. tap the troop card before the map',
    empty: 'No notes yet. They come after she uses your phone for something.',
  },
  strategy: {
    title: 'Her strategies',
    intro:
      'How to play a game or app, in free text. Her planner reads every strategy for the place whenever she plans ' +
      'before acting; after play, her strategy review keeps her own. It may rewrite one of yours that a plan played ' +
      'and play showed wrong (your words stay in its history), never remove it. Pin one to keep it exactly as it is.',
    placeholder: 'A strategy of yours, e.g. against a Town Hall in the middle, Dragon Duke at a top corner first',
    empty: 'No strategies yet. Add one, or they come after she plays something.',
  },
  thing: {
    title: 'What she knows of things there',
    intro:
      'One note per building, trap, hero, troop or spell she has met in a game: what it looks like, where it turns ' +
      'up, what it did, what worked against it. Her strategy review keeps her own from what play showed (seen once ' +
      'is to try), and for things she met, from what she knows of the game (marked as not seen until play bears ' +
      'it out). Her planner reads them, and she can talk about them. Yours are never changed by her reviews.',
    placeholder: 'A note of yours, e.g. Monolith: dark obelisk on Town Hall 15+, melts strong single troops',
    empty: 'Nothing yet. These come after she plays a game, or add one.',
  },
}

/** What she learned in a place, per app: hers from practice, yours by your word, of one kind (tool notes,
 *  strategies or things). Edit or remove any; an edit makes a note yours. Pin one to keep it as it is without making it yours. */
export function PracticeNotes({ kind = 'tool' }: { kind?: PracticeNoteKind }) {
  const copy = COPY[kind]
  const [notes, setNotes] = useState<PracticeNote[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [place, setPlace] = useState('')
  const [text, setText] = useState('')

  const load = useCallback(async () => {
    try {
      setNotes(await practiceApi.notes())
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load her notes.')
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  async function act(fn: () => Promise<unknown>) {
    try {
      await fn()
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'That did not work.')
    }
  }

  const byPlace = useMemo(() => {
    const groups = new Map<string, PracticeNote[]>()
    const mine = (notes ?? []).filter((n) => (n.kind ?? 'tool') === kind)
    for (const note of mine) {
      const list = groups.get(note.place) ?? []
      list.push(note)
      groups.set(note.place, list)
    }
    return [...groups.entries()]
  }, [notes, kind])

  return (
    <section className="mt-12 mb-10">
      <h2 className="text-sm font-semibold">{copy.title}</h2>
      <p className="mt-1 mb-4 text-xs text-[#8C97A3]">{copy.intro}</p>
      {error && <p className="mb-3 text-[13px] text-[#FF8A80]">{error}</p>}
      <form
        className="mb-6 flex flex-col gap-2 sm:flex-row"
        onSubmit={(event) => {
          event.preventDefault()
          const where = place.trim()
          if (!where || !text.trim()) return
          void act(async () => {
            await practiceApi.create(where, text.trim(), kind)
            setText('')
          })
        }}
      >
        <input
          value={place}
          onChange={(event) => setPlace(event.target.value)}
          placeholder="App (as the screen names it)"
          aria-label="App"
          className="rounded-md border border-[#1C2228] bg-[#0F1317] px-3 py-2 text-[13px] sm:w-56"
        />
        {kind !== 'tool' ? (
          <textarea
            value={text}
            onChange={(event) => setText(event.target.value)}
            placeholder={copy.placeholder}
            aria-label={kind === 'strategy' ? 'Strategy' : 'Thing'}
            rows={2}
            maxLength={kind === 'strategy' ? 800 : 500}
            className="min-w-0 flex-1 rounded-md border border-[#1C2228] bg-[#0F1317] px-3 py-2 text-[13px]"
          />
        ) : (
          <input
            value={text}
            onChange={(event) => setText(event.target.value)}
            placeholder={copy.placeholder}
            aria-label="Note"
            className="min-w-0 flex-1 rounded-md border border-[#1C2228] bg-[#0F1317] px-3 py-2 text-[13px]"
          />
        )}
        <button type="submit" className="rounded-md border border-[#2B4A5C] px-3 py-2 text-[13px] text-[#7FB8D8]">
          Add
        </button>
      </form>
      {notes === null && !error && <p className="text-[13px] text-[#8C97A3]">Reading…</p>}
      {notes !== null && byPlace.length === 0 && <p className="text-[13px] text-[#8C97A3]">{copy.empty}</p>}
      {byPlace.map(([where, list]) => (
        <div key={where} className="mb-6">
          <h3 className="mb-2 text-[13px] font-semibold text-[#C9D1D9]">{where}</h3>
          <ul className="flex flex-col gap-2">
            {list.map((note) => (
              <Note key={note.id} note={note} act={act} />
            ))}
          </ul>
        </div>
      ))}
    </section>
  )
}

function Note({ note, act }: { note: PracticeNote; act: (fn: () => Promise<unknown>) => Promise<void> }) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(note.text)
  const label =
    note.source === 'user'
      ? 'yours'
      : note.basis === 'general'
        ? 'game knowledge, not seen'
        : note.status === 'to_try'
          ? 'to try'
          : 'known'
  const badge = BADGE[note.source === 'user' ? 'yours' : note.status]
  return (
    <li className="rounded-md border border-[#1C2228] bg-[#0B0E11] px-3 py-2">
      <div className="flex items-start gap-2">
        <span className={`mt-0.5 shrink-0 rounded border px-1.5 text-[11px] ${badge}`}>{label}</span>
        {note.pinned && (
          <span
            className="mt-0.5 shrink-0 rounded border border-[#5C4A2B] bg-[#221A0E] px-1.5 text-[11px] text-[#D8B87F]"
            title="Her reviews read it but never rewrite or remove it"
          >
            pinned
          </span>
        )}
        {editing ? (
          <textarea
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            aria-label="Edit note"
            rows={2}
            className="min-w-0 flex-1 rounded border border-[#1C2228] bg-[#0F1317] px-2 py-1 text-[13px]"
          />
        ) : (
          <p className="min-w-0 flex-1 text-[13px] leading-relaxed">{note.text}</p>
        )}
      </div>
      {note.evidence && !editing && <p className="mt-1 pl-12 text-[12px] text-[#8C97A3]">From: {note.evidence}</p>}
      <div className="mt-1 flex gap-3 pl-12 text-[12px] text-[#8C97A3]">
        {note.tool && <span>{note.tool}</span>}
        {editing ? (
          <>
            <button
              type="button"
              className="text-[#7FB8D8]"
              onClick={() => void act(() => practiceApi.update(note.id, { text: draft })).then(() => setEditing(false))}
            >
              Save
            </button>
            <button type="button" onClick={() => { setDraft(note.text); setEditing(false) }}>
              Cancel
            </button>
          </>
        ) : (
          <>
            <button type="button" className="hover:text-[#C9D1D9]" onClick={() => setEditing(true)}>
              Edit
            </button>
            <button
              type="button"
              className="hover:text-[#D8B87F]"
              aria-pressed={note.pinned}
              onClick={() => void act(() => practiceApi.update(note.id, { pinned: !note.pinned }))}
            >
              {note.pinned ? 'Unpin' : 'Pin'}
            </button>
            <button
              type="button"
              className="hover:text-[#F08AB0]"
              onClick={() => {
                if (window.confirm('Remove this note?')) void act(() => practiceApi.remove(note.id))
              }}
            >
              Remove
            </button>
          </>
        )}
      </div>
    </li>
  )
}
