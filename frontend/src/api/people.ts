import { api } from './client'
import type { PersonLink } from '../types/people'

/** The people she found to be one person (owner only): read them, undo one. */
export const peopleApi = {
  links: () => api.get<PersonLink[]>('/memory/person-links'),
  undo: (id: string, reason?: string) => api.post<PersonLink>(`/memory/person-links/${id}/undo`, { reason }),
}
