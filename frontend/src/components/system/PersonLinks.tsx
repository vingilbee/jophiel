import { useCallback, useEffect, useState } from 'react'
import { peopleApi } from '../../api/people'
import type { PersonLink, PersonLinkBasis } from '../../types/people'

const BASIS_LABEL: Record<PersonLinkBasis, string> = {
  owner: 'you said so',
  seen: 'she saw it herself',
  claimed: 'only their own word',
}

function when(at: string): string {
  return new Date(at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

/** The people she found to be one person: someone on your phone and someone you told her about, an old number and
 *  a new one. A link moves nothing, so undoing one leaves each side exactly what it had. Nothing here needs you. */
export function PersonLinks() {
  const [links, setLinks] = useState<PersonLink[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      setLinks(await peopleApi.links())
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load who she linked.')
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const undo = async (link: PersonLink) => {
    try {
      await peopleApi.undo(link.id)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'That did not work.')
    }
  }

  const live = (links ?? []).filter((l) => !l.undone_at)
  const undone = (links ?? []).filter((l) => l.undone_at)

  return (
    <section className="mb-10">
      <h2 className="text-sm font-semibold">People she knows are one person</h2>
      <p className="mt-1 mb-4 text-xs text-[#8C97A3]">
        When she realises two people she knows are the same person, she links them. Reading either one reads both.
        Undoing a link gives each side back exactly what it had.
      </p>
      {error && <p className="mb-3 text-[13px] text-[#FF8A80]">{error}</p>}
      {links === null && !error && <p className="text-[13px] text-[#8C97A3]">Reading…</p>}
      {links !== null && links.length === 0 && (
        <p className="text-[13px] text-[#8C97A3]">No links yet.</p>
      )}
      <ul className="flex flex-col gap-2">
        {live.map((link) => (
          <li key={link.id} className="rounded-md border border-[#1C2228] bg-[#0B0E11] px-3 py-2 text-[13px]">
            <div className="flex items-baseline justify-between gap-3">
              <span className="text-[#C9D1D9]">
                {link.a.text} <span className="text-[#8C97A3]">is</span> {link.b.text}
              </span>
              <button
                type="button"
                className="shrink-0 text-[12px] text-[#8C97A3] hover:text-[#F08AB0]"
                onClick={() => void undo(link)}
              >
                Undo
              </button>
            </div>
            <p className="mt-1 text-[12px] leading-relaxed text-[#8C97A3]">
              {BASIS_LABEL[link.basis]} · {when(link.created_at)} · <span className="text-[#B9A2F0]">{link.reason}</span>
            </p>
          </li>
        ))}
      </ul>
      {undone.length > 0 && (
        <details className="mt-3 text-[12px] text-[#8C97A3]">
          <summary className="cursor-pointer">Undone ({undone.length})</summary>
          <ul className="mt-2 flex flex-col gap-1">
            {undone.map((link) => (
              <li key={link.id}>
                {link.a.text} / {link.b.text}: undone {when(link.undone_at as string)}
                {link.undone_reason ? `, ${link.undone_reason}` : ''}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  )
}
