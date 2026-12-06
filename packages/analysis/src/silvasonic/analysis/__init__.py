"""The skeleton every analysis worker runs on (architecture review R2).

An analyzer, such as the bat worker, decides four things: which recordings
it can analyse, where their audio lies, how its model gets ready and how one
recording is analysed. The loop around that is written once, here: claiming,
giving up, finishing, giving a claim back, and what becomes of a recording
that is not analysed (:mod:`silvasonic.analysis.policy`). Only analysis
workers import this package.
"""
