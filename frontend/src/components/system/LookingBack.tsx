import { useEffect, useState } from 'react'
import { peopleApi } from '../../api/people'
import type { PersonLookingBack } from '../../types/people'

const WHERE = { app: 'in the app', phone: 'on your phone' } as const

/** What she's still trying to understand about one person, and her looks back that covered them (app and phone).
 *  For you: your own id. */
export function LookingBack({ personId, title }: { personId: string; title?: string }) {
  const [found, setFound] = useState<PersonLookingBack | 'error' | null>(null)

  useEffect(() => {
    let live = true
    peopleApi
      .lookingBack(personId)
      .then((value) => live && setFound(value))
      .catch(() => live && setFound('error'))
    return () => {
      live = false
    }
  }, [personId])

  if (found === null) return <p className="mt-2 text-[12px] text-[#8C97A3]">Reading…</p>
  if (found === 'error') return <p className="mt-2 text-[12px] text-[#FF8A80]">Could not read her looks back.</p>
  const reviews = found.reviews.filter((r) => r.outcome === 'reviewed')
  if (found.watch.length === 0 && reviews.length === 0) {
    return title ? null : <p className="mt-2 text-[12px] text-[#8C97A3]">She hasn't looked back on them yet.</p>
  }
  return (
    <div className="mt-2 border-t border-[#1C2228] pt-2 text-[12px]">
      {title && <h3 className="mb-1 text-[13px] font-semibold text-[#C9D1D9]">{title}</h3>}
      {found.watch.length > 0 && (
        <>
          <p className="text-[#8C97A3]">Still trying to understand:</p>
          <ul className="mb-2 flex flex-col gap-1">
            {found.watch.map((line) => (
              <li key={line} className="text-[#C9D1D9]">
                {line}
              </li>
            ))}
          </ul>
        </>
      )}
      {reviews.length > 0 && (
        <>
          <p className="text-[#8C97A3]">Her looks back:</p>
          <ul className="flex flex-col gap-1.5">
            {reviews.map((r) => (
              <li key={r.id} className="text-[#C9D1D9]">
                <span className="text-[#8C97A3]">
                  {new Date(r.created_at).toLocaleString()} · {WHERE[r.source] ?? r.source} ·{' '}
                </span>
                {r.summary}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  )
}
