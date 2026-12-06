import { api } from './client'
import type { KnownPerson, PersonLink } from '../types/people'

/** The people she knows (owner only): everyone, erase one; the ones she found to be one person: read, undo one. */
export const peopleApi = {
  everyone: () => api.get<KnownPerson[]>('/memory/everyone'),
  erase: (id: string) => api.delete<void>(`/memory/people/${id}`),
  links: () => api.get<PersonLink[]>('/memory/person-links'),
  undo: (id: string, reason?: string) => api.post<PersonLink>(`/memory/person-links/${id}/undo`, { reason }),
}
