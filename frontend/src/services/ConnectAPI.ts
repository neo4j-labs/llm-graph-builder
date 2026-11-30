import api, { createCredentialsFormData } from '../API/Index';
import { UserCredentials } from '../types';

const connectAPI = async (userCredentials: UserCredentials) => {
  try {
    const formData = createCredentialsFormData(userCredentials);
    const response = await api.post(`/connect`, formData, {
      headers: {
        'Content-Type': 'multipart/form-data',
      },
    });
    return response;
  } catch (error) {
    console.log('Error in connecting to the Neo4j instance :', error);
    throw error;
  }
};

const envConnectionAPI = async () => {
  try {
    const connectionUrl = `/backend_connection_configuration`;
    const response = await api.post(connectionUrl);
    return response;
  } catch (error) {
    console.log('API Connection error', error);
    throw error;
  }
};

// Forget the server session cookie on disconnect. Failure is harmless (the cookie expires).
const clearSessionAPI = async () => {
  try {
    await api.post(`/clear_session`);
  } catch {
    // ignore: the cookie expires on its own after 12 h
  }
};

export { connectAPI, envConnectionAPI, clearSessionAPI };
