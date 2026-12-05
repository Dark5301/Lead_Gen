export function FieldError({ id, message }: { id: string; message: string | undefined }) {
  if (!message) return null;
  return (
    <p id={id} role="alert" className="text-xs text-rose-600 dark:text-rose-400">
      {message}
    </p>
  );
}
