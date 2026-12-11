import { useCallback, useEffect, useState } from 'react'
import { peopleApi } from '../../api/people'
import type { KnownPerson, PersonMemory } from '../../types/people'
import { LookingBack } from './LookingBack'

/** Everyone she knows besides you, after her own row (what she keeps about herself). Erasing someone is your privacy
 *  switch: what's about them and what they told her goes for good (her own sent text stays). Asking her to forget
 *  something is different: she lets it go. Her own row is never erased whole: you erase her memories one at a time,
 *  and never rewrite them (her words stay hers). */
export function PeopleKnown() {
  const [people, setPeople] = useState<KnownPerson[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [confirming, setConfirming] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [open, setOpen] = useState<string | null>(null)
  const [memories, setMemories] = useState<Record<string, PersonMemory[] | 'error'>>({})

  const toggle = async (person: KnownPerson) => {
    if (open === person.id) {
      setOpen(null)
      return
    }
    setOpen(person.id)
    try {
      const found = await peopleApi.memories(person.id)
      setMemories((m) => ({ ...m, [person.id]: found }))
    } catch {
      setMemories((m) => ({ ...m, [person.id]: 'error' }))
    }
  }

  const load = useCallback(async () => {
    try {
      setPeople(await peopleApi.everyone())
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load who she knows.')
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const eraseHers = async (person: KnownPerson, memory: PersonMemory) => {
    try {
      await peopleApi.eraseHerMemory(person.id, memory.id)
      setMemories((m) => {
        const had = m[person.id]
        return Array.isArray(had) ? { ...m, [person.id]: had.filter((x) => x.id !== memory.id) } : m
      })
      setPeople((p) => p && p.map((x) => (x.id === person.id ? { ...x, memories: Math.max(0, x.memories - 1) } : x)))
    } catch (err) {
      setError(err instanceof Error ? err.message : 'That did not work.')
    }
  }

  const erase = async (person: KnownPerson) => {
    setBusy(true)
    try {
      await peopleApi.erase(person.id)
      setConfirming(null)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'That did not work.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="mb-10">
      <h2 className="text-sm font-semibold">People she knows</h2>
      <p className="mt-1 mb-4 text-xs text-[#8C97A3]">
        Erasing someone removes what she keeps about them and what they told her, for good. It can't be undone.
      </p>
      {error && <p className="mb-3 text-[13px] text-[#FF8A80]">{error}</p>}
      {people === null && !error && <p className="text-[13px] text-[#8C97A3]">Reading…</p>}
      {people !== null && people.length === 0 && <p className="text-[13px] text-[#8C97A3]">No one yet.</p>}
      <ul className="flex flex-col gap-2">
        {(people ?? []).map((person) => (
          <li key={person.id} className="rounded-md border border-[#1C2228] bg-[#0B0E11] px-3 py-2 text-[13px]">
            <div className="flex items-baseline justify-between gap-3">
              <span className="text-[#C9D1D9]">{person.text}</span>
              {person.is_self ? null : confirming === person.id ? (
                <span className="flex shrink-0 gap-3 text-[12px]">
                  <button
                    type="button"
                    disabled={busy}
                    className="text-[#FF8A80] hover:underline disabled:opacity-50"
                    onClick={() => void erase(person)}
                  >
                    Erase for good
                  </button>
                  <button
                    type="button"
                    className="text-[#8C97A3] hover:text-[#C9D1D9]"
                    onClick={() => setConfirming(null)}
                  >
                    Cancel
                  </button>
                </span>
              ) : (
                <button
                  type="button"
                  className="shrink-0 text-[12px] text-[#8C97A3] hover:text-[#FF8A80]"
                  onClick={() => setConfirming(person.id)}
                >
                  Erase
                </button>
              )}
            </div>
            <p className="mt-1 text-[12px] text-[#8C97A3]">
              {person.is_self
                ? 'what she keeps about herself'
                : person.how === 'talked'
                  ? 'writes to you on your phone'
                  : 'only talked about'}{' '}
              ·{' '}
              <button
                type="button"
                className="hover:text-[#C9D1D9] hover:underline"
                aria-expanded={open === person.id}
                onClick={() => void toggle(person)}
              >
                {person.memories} {person.memories === 1 ? 'memory' : 'memories'}
              </button>
            </p>
            {open === person.id && (
              <PersonMemories
                found={memories[person.id]}
                hers={person.is_self}
                onErase={person.is_self ? (m) => void eraseHers(person, m) : undefined}
              />
            )}
            {open === person.id && !person.is_self && <LookingBack personId={person.id} />}
          </li>
        ))}
      </ul>
    </section>
  )
}

function PersonMemories({
  found,
  hers,
  onErase,
}: {
  found: PersonMemory[] | 'error' | undefined
  hers: boolean
  onErase?: (memory: PersonMemory) => void
}) {
  if (found === undefined) return <p className="mt-2 text-[12px] text-[#8C97A3]">Reading…</p>
  if (found === 'error') return <p className="mt-2 text-[12px] text-[#FF8A80]">Could not read them.</p>
  if (found.length === 0) return <p className="mt-2 text-[12px] text-[#8C97A3]">Nothing yet.</p>
  return (
    <ul className="mt-2 flex flex-col gap-1.5 border-t border-[#1C2228] pt-2">
      {found.map((m) => (
        <li key={m.id} className={`text-[12px] ${m.let_go ? 'text-[#5C6670]' : 'text-[#C9D1D9]'}`}>
          {m.text}
          <span className="ml-1 text-[#8C97A3]">
            {hers && m.basis === 'said'
              ? '· in her own words'
              : m.told_by
                ? `· told by ${m.told_by}`
                : hers
                  ? '· from a record of it'
                  : '· she saw it'}
            {m.always_shown && ' · kept with them'}
            {m.let_go && ' · let go'}
          </span>
          {onErase && (
            <button
              type="button"
              className="ml-2 text-[#8C97A3] hover:text-[#FF8A80]"
              onClick={() => onErase(m)}
            >
              Erase
            </button>
          )}
        </li>
      ))}
    </ul>
  )
}
