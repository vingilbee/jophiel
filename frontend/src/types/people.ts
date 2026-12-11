/** Two records she found to be one person (backend services/people.py): a record, never a merge. */
export type PersonLinkBasis = 'owner' | 'seen' | 'claimed'

export interface PersonLinkSide {
  id: string
  /** How she reads them: "the user", "Rina" on their phone [person:…], their sister Nora [entity:…]. */
  text: string
  owner: boolean
  phone: boolean
}

export interface PersonLink {
  id: string
  a: PersonLinkSide
  b: PersonLinkSide
  /** Whose word it rests on: yours, what she saw herself, or only the person's own claim. */
  basis: PersonLinkBasis
  /** Her own words for why. */
  reason: string
  message_id: string | null
  phone_conversation_id: string | null
  created_at: string
  undone_at: string | null
  undone_reason: string | null
}

/** One look back that covered someone (backend services/conversation_review.py): in the app chat or a chat on
 *  your phone. */
export interface PersonReview {
  id: string
  source: 'app' | 'phone'
  outcome: string
  summary: string | null
  looking_back: string | null
  created_at: string
}

/** What she's still trying to understand about someone, and her looks back that covered them. */
export interface PersonLookingBack {
  watch: string[]
  reviews: PersonReview[]
}

/** Someone she knows besides you (backend people.everyone); her own row comes first (is_self). */
export interface KnownPerson {
  id: string
  text: string
  /** talked: writes to you on the phone; heard: only talked about; self: what she keeps about herself. */
  how: 'talked' | 'heard' | 'self'
  phone: boolean
  /** What she keeps about them or that they told her. */
  memories: number
  /** Her own row: never erased whole; you erase her memories one at a time, never rewrite them. */
  is_self: boolean
}

/** One memory about someone or that they told her (backend people.memories_of). */
export interface PersonMemory {
  id: string
  kind: 'fact' | 'episode'
  text: string
  /** Who it's about, as she reads them. */
  about: string | null
  /** Who told her (none: she saw it herself). */
  told_by: string | null
  basis: 'said' | 'told' | 'saw' | null
  /** Kept with them, shown whenever she's with them (a request for space). */
  always_shown: boolean
  let_go: boolean
  created_at: string
}
