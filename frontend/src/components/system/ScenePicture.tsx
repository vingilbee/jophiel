import type { MindFeed, SceneLine } from '../../types/system'
import { ago, clock, join } from './format'
import { Entry, Timeline } from './log'

const PART: Record<SceneLine['part'], string> = {
  people: 'People', around: 'Around them', ahead: 'Coming up', unknown: 'What she doesn’t know',
}
const HOW: Record<SceneLine['how'], string> = {
  told: 'told', looked_up: 'she looked it up', sensed: 'from the phone', guessed: 'her guess',
}
const OP: Record<string, string> = {
  add: 'new', change: 'reworded', confirm: 'still so', doubt: 'in doubt', end: 'over', faded: 'faded', 'time came': 'its time came',
}

/** A clock time without seconds: a line's own times are only that exact. */
const at = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })

function Line({ line }: { line: SceneLine }) {
  const ended = line.ended_at !== null
  return (
    <Entry
      at={line.ended_at ?? line.seen_at}
      tone={ended ? 'muted' : undefined}
      meta={join(ended && PART[line.part], HOW[line.how], `since ${at(line.since)}`, line.until && `until ${at(line.until)}`)}
      more={
        <ol className="space-y-2">
          {line.changes.map((c, i) => (
            <li key={i}>
              <span className="text-[#7D8790] tabular-nums" title={`${ago(c.at)} ago`}>{clock(c.at)} · {OP[c.op] ?? c.op}: </span>
              {c.why}
              {c.was && <span className="block text-[13px] text-[#7D8790]">Before: {c.was}</span>}
            </li>
          ))}
        </ol>
      }
      moreLabel="Why it changed"
    >
      {line.text}
      {!ended && line.doubt && <p className="mt-1.5 text-[14px] text-[#FFB27A]">In doubt: {line.doubt}</p>}
      {ended && <p className="mt-1 text-[13.5px]">Ended: {line.ended_why}</p>}
    </Entry>
  )
}

/** Her picture of what's going on: her own moment first (code writes that from records), then the owner's, in lines a
 *  small model keeps, each with how she knows it and why it changed. */
export function ScenePicture({ scene }: { scene: MindFeed['scene'] }) {
  if (!scene) {
    return <p className="mt-3 text-[14px] text-[#8C97A3]">No picture yet. It starts with the next thing one of you says.</p>
  }
  return (
    <div className="mt-3 space-y-6">
      <div>
        <h3 className="text-[13px] font-semibold text-[#C9D1D9]">Her moment</h3>
        <ul className="mt-1.5 max-w-[68ch] space-y-1 text-[15px] leading-relaxed text-[#DDE3E8]">
          {scene.her.map((line) => <li key={line}>{line}</li>)}
        </ul>
      </div>
      {scene.lines.length > 0 && (
        <h3 className="text-[13px] font-semibold text-[#C9D1D9]">{scene.name ? `${scene.name}’s moment` : 'Your moment'}</h3>
      )}
      {(Object.keys(PART) as SceneLine['part'][]).map((part) => {
        const lines = scene.lines.filter((line) => line.part === part)
        return lines.length > 0 && (
          <div key={part}>
            <h4 className="text-[13px] text-[#AEB7BF]">{PART[part]}</h4>
            <Timeline empty="">{lines.map((line) => <Line key={line.id} line={line} />)}</Timeline>
          </div>
        )
      })}
      {scene.lines.length === 0 && <p className="text-[14px] text-[#8C97A3]">She knows of nothing going on with {scene.name ?? 'you'} right now.</p>}
      {scene.ended.length > 0 && (
        <details>
          <summary className="cursor-pointer text-[14px] text-[#AEB7BF] hover:text-white">What ended lately ({scene.ended.length})</summary>
          <Timeline empty="">{scene.ended.map((line) => <Line key={line.id} line={line} />)}</Timeline>
        </details>
      )}
    </div>
  )
}
