import { describe, expect, it } from 'vitest';
import { WAKE_RE, cleanCommand, findWake } from './voice';

function command(text: string): string | null {
  const m = text.match(WAKE_RE);
  return m ? cleanCommand(text.replace(m[0], ' ')) : null;
}

describe('wake word', () => {
  it('extracts the request after "Jarvis"', () => {
    expect(command('Jarvis, what time is it?')).toBe('what time is it?');
    expect(command('Hey Jarvis turn on focus mode.')).toBe('turn on focus mode.');
    expect(command('Okay, Jarvis. Tell me a joke')).toBe('Tell me a joke');
  });

  it('accepts common mishearings', () => {
    expect(command('Javas, what time is it?')).toBe('what time is it?');
    expect(command('Jervis open my notes')).toBe('open my notes');
  });

  it('handles the wake word on its own or at the end', () => {
    expect(command('Jarvis.')).toBe('');
    expect(command('what is the weather, Jarvis?')).toBe('what is the weather');
  });

  it('ignores speech not addressed to Jarvis', () => {
    expect(command('I was talking to Jarvinder yesterday')).toBeNull();
    expect(command('what time is it')).toBeNull();
  });
});

describe('fuzzy wake word', () => {
  const cmd = (t: string) => findWake(t)?.command ?? null;
  it('accepts close mishearings and split names', () => {
    expect(cmd('Garvis, open notepad')).toBe('open notepad');
    expect(cmd('Charvis what time is it')).toBe('what time is it');
    expect(cmd('hey jar vis play music')).toBe('play music');
    expect(cmd('Jarvi, take a look at this')).toBe('take a look at this');
  });
  it('does not fire on unrelated words', () => {
    expect(cmd('we need better customer service')).toBeNull();
    expect(cmd('Travis is coming over')).toBeNull();
    expect(cmd('the harvest was good this year')).toBeNull();
    expect(cmd('Time let the charge be the model a worker letter')).toBeNull();
  });
});
