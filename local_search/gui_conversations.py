"""Conversation history, export and retry controls."""
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path


class ConversationsView:
    def save_conversation(self):
        if not self.transcript:return
        try:
            self.session_id=self.conversation_store.save({'title':next((item['text'][:90] for item in self.transcript if item['speaker']=='You'),'Conversation'),
                'library':self.conversation_library,'library_binding':list(self.library_origin()),'conversation':self.conversation,'transcript':self.transcript,
                'turns':self.turns,'evidence':self.conversation_evidence,'last_attempt':self.last_attempt,'conversation_omitted':self.conversation_omitted},self.session_id)
        except OSError as error:self.status.set('Answer kept in this window; conversation save failed: '+str(error))

    def open_conversations(self):
        if self.busy:return
        window=tk.Toplevel(self.root);window.title('Saved conversations');window.geometry('680x420')
        items=self.conversation_store.listing();listing=tk.Listbox(window);listing.pack(fill='both',expand=True,padx=12,pady=12)
        for item in items:listing.insert('end',time.strftime('%Y-%m-%d %H:%M',time.localtime(item['updated_at']))+' · '+str(item['title']))
        def load():
            selected=listing.curselection()
            if not selected:return
            try:
                value=self.conversation_store.load(items[selected[0]]['id'])
                if value.get('library_binding')!=list(self.library_origin()):raise ValueError('Choose this conversation’s library in Settings before resuming it.')
                self.new_conversation();self.session_id=value['id'];self.conversation=value['conversation'];self.conversation_library=value['library'];self.turns=value['turns'];self.conversation_evidence=value.get('evidence');self.last_attempt=value.get('last_attempt');self.conversation_omitted=value.get('conversation_omitted',0)
                self.conversation_turn=max([item.get('turn_id',0) for item in value['transcript']]+[0])
                for item in value['transcript']:
                    self.question_serial+=1;result=next((turn['result'] for turn in self.turns if turn.get('turn_id')==item.get('turn_id')),None) if item['speaker']=='Assistant' else None
                    self.append_chat(item['speaker'],item['text'],item.get('sources',[]),result or {} if item['speaker']=='Assistant' else None,record=False)
                self.transcript=value['transcript'];self.trace_selector.configure(values=['Current turn']+[turn['label'] for turn in self.turns]);self.retry_button.configure(state='normal' if self.last_attempt and self.last_attempt.get('failed') else 'disabled')
                self.chat_status.set('Conversation restored. Previous excerpts will be checked again before reuse.');self.tabs.select(self.ask_tab);window.destroy()
            except (OSError,ValueError,KeyError,TypeError) as error:messagebox.showerror('Saved conversation',str(error),parent=window)
        ttk.Button(window,text='Open selected conversation',command=load).pack(pady=(0,12))

    def copy_answer(self):
        answer=next((item for item in reversed(self.transcript) if item['speaker']=='Assistant'),None)
        if answer:
            from .conversations import export_text
            self.root.clipboard_clear();self.root.clipboard_append(export_text([answer]));self.status.set('Last answer and source links copied.')

    def export_conversation(self):
        if not self.transcript:return
        path=filedialog.asksaveasfilename(parent=self.root,defaultextension='.md',filetypes=[('Markdown','*.md'),('Text','*.txt')])
        if path:
            from .conversations import export_text
            try:Path(path).write_text(export_text(self.transcript),'utf-8');self.status.set('Conversation exported.')
            except OSError as error:messagebox.showerror('Export conversation',str(error),parent=self.root)

    def retry_question(self):
        if self.busy or not self.last_attempt or not self.last_attempt.get('failed'):return
        self.conversation=list(self.last_attempt['prior']);self.conversation_evidence=self.last_attempt.get('evidence');self.question.set(self.last_attempt['question']);self.question_model()
