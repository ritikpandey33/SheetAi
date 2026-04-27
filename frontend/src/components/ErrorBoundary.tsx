import { Component } from 'react';
import type { ErrorInfo, ReactNode } from 'react';

interface Props {
  children?: ReactNode;
}

interface State {
  hasError: boolean;
  error: Error | null;
  errorInfo: ErrorInfo | null;
}

export class ErrorBoundary extends Component<Props, State> {
  public state: State = {
    hasError: false,
    error: null,
    errorInfo: null
  };

  public static getDerivedStateFromError(error: Error): State {
    return { hasError: true, error, errorInfo: null };
  }

  public componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    console.error('Uncaught error:', error, errorInfo);
    this.setState({ error, errorInfo });
  }

  public render() {
    if (this.state.hasError) {
      return (
        <div className="min-h-screen bg-red-50 p-8 flex flex-col items-center justify-center font-sans">
          <div className="bg-white p-6 rounded-lg shadow-xl max-w-3xl w-full border border-red-200">
            <h1 className="text-2xl font-bold text-red-600 mb-4">Frontend Crash Detected</h1>
            <p className="text-gray-700 mb-4">Please screenshot this and send it to me:</p>
            
            <div className="bg-gray-900 text-green-400 p-4 rounded overflow-auto font-mono text-sm max-h-[400px]">
              <div className="text-red-400 font-bold mb-2">{this.state.error?.toString()}</div>
              <div>{this.state.errorInfo?.componentStack}</div>
            </div>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}
