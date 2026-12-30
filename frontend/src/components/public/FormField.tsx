import { useState, type InputHTMLAttributes, type ReactNode } from 'react'
import { LockKeyhole, Mail } from 'lucide-react'

type Props = InputHTMLAttributes<HTMLInputElement> & { label: string; error?: string; suffix?: ReactNode; icon?: 'email' | 'password' }
export function FormField({ label, id, error, suffix, icon, ...props }: Props) {
  const fieldId = id ?? props.name
  const errorId = `${fieldId}-error`
  return <div className="public-field"><label htmlFor={fieldId}>{label}</label><div className="public-input-wrap">{icon === 'email' && <Mail className="public-field-icon" aria-hidden="true" />}{icon === 'password' && <LockKeyhole className="public-field-icon" aria-hidden="true" />}<input className={icon ? 'public-input--icon' : undefined} id={fieldId} aria-invalid={Boolean(error)} aria-describedby={error ? errorId : undefined} {...props} />{suffix}</div>{error && <p className="public-field-error" id={errorId}>{error}</p>}</div>
}

export function PasswordField({ label, id, error, ...props }: Omit<Props, 'type' | 'suffix'>) {
  const [visible, setVisible] = useState(false)
  return <FormField {...props} icon="password" id={id} label={label} error={error} type={visible ? 'text' : 'password'} suffix={<button className="public-visibility" type="button" aria-label={`${visible ? 'Hide' : 'Show'} ${label.toLowerCase()}`} aria-pressed={visible} onClick={() => setVisible((value) => !value)}>{visible ? 'Hide' : 'Show'}</button>} />
}

export function TextAreaField({ label, id, error, ...props }: { label: string; id: string; error?: string } & React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  const errorId = `${id}-error`
  return <div className="public-field"><label htmlFor={id}>{label}</label><textarea id={id} aria-invalid={Boolean(error)} aria-describedby={error ? errorId : undefined} {...props} />{error && <p className="public-field-error" id={errorId}>{error}</p>}</div>
}

export function FormFeedback({ children, kind = 'error' }: { children: ReactNode; kind?: 'error' | 'success' }) {
  return <p className={`public-feedback public-feedback--${kind}`} role={kind === 'error' ? 'alert' : 'status'}>{children}</p>
}
