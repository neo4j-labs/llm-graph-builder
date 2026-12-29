import { eventResponsetypes } from '../types';
import { url } from '../utils/Utils';
import { getAuthToken } from '../API/Index';

export async function triggerStatusUpdateAPI(name: string, datahandler: (i: eventResponsetypes) => void) {
  const token = await getAuthToken();
  const headers: Record<string, string> = {
    Accept: 'text/event-stream',
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  // Use fetch streaming instead of EventSource so the bearer token stays in the Authorization
  // header rather than leaking in URL query parameters, while still sending the session cookie.
  const response = await fetch(`${url()}/update_extract_status/${encodeURIComponent(name)}`, {
    method: 'GET',
    headers,
    credentials: 'include',
  });

  if (!response.ok || !response.body) {
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  try {
    let reading = true;
    while (reading) {
      const { value, done } = await reader.read();
      if (done) {
        reading = false;
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() ?? '';

      for (const line of lines) {
        if (!line.startsWith('data:')) {
          continue;
        }
        const payload = line.slice(5).trim();
        if (!payload) {
          continue;
        }
        const eventResponse = JSON.parse(payload);
        datahandler(eventResponse);
        if (
          eventResponse.status === 'Completed' ||
          eventResponse.status === 'Failed' ||
          eventResponse.status === 'Cancelled'
        ) {
          await reader.cancel();
          return;
        }
      }
    }
  } finally {
    reader.releaseLock();
  }
}
