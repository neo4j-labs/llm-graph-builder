/**
 * UTF-8 safe base64.
 *
 * Plain btoa() only accepts Latin-1 and throws for characters such as "é" in some inputs, "密" or
 * emoji, so passwords containing them could not be sent. The backend decodes base64 -> UTF-8
 * (src/entities/user_credential.py::_decode_password), so this encoding matches it. For ASCII
 * input the result is identical to btoa().
 */
export const toBase64Utf8 = (value: string): string => {
  const bytes = new TextEncoder().encode(value);
  let binary = '';
  bytes.forEach((b) => {
    binary += String.fromCharCode(b);
  });
  return btoa(binary);
};

/** Inverse of toBase64Utf8. Falls back to the raw Latin-1 decoding for values written by plain btoa(). */
export const fromBase64Utf8 = (value: string): string => {
  const binary = atob(value);
  try {
    const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    return binary;
  }
};
