import { RequirementsApp } from './RequirementsApp';

/**
 * Requirements plugin page root (React).
 *
 * The legacy DOM controller has been fully replaced by React components:
 * RequirementsApp orchestrates the three main views (documents / requirements / compare),
 * the review view and the document-level dialogs.
 */
export function RequirementsPage() {
  return <RequirementsApp />;
}
